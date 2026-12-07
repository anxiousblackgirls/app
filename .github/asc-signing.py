# Copyright (c) 2026 Anxious Black Girls, LLC. All rights reserved. See LICENSE.
# Sets up App Store signing on the GitHub Mac using the App Store Connect API key.
# 1. Uses ONE Apple Distribution certificate for every build. Its private key is worked out
#    the same way each time from the App Store Connect key (a secret we already have), so
#    no extra secret is needed and builds stop creating and revoking certificates.
#    A new certificate is made only the first time, or when the current one is about to
#    expire. Only then, if the team is at Apple's limit, the oldest one is revoked.
# 2. Reuses the App Store provisioning profile for com.anxiousblackgirls.app while it is
#    valid and holds that certificate; otherwise makes a new one.
# 3. Does the same for the home screen widget (com.anxiousblackgirls.app.widget), registering it if needed.
# 4. Writes signing.p12, both profiles, and their UUIDs for the next build steps.
# Needs: KEY_ID, ISSUER, RUNNER_TEMP, and $RUNNER_TEMP/AuthKey.p8.
import base64, json, os, time, urllib.error, urllib.request
import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

BUNDLE = "com.anxiousblackgirls.app"
PROFILE_NAME = "ABG App Store (GitHub builds)"
TMP = os.environ["RUNNER_TEMP"]
P12_PASS = os.environ.get("P12_PASS", "abg-ci")

key = open(os.path.join(TMP, "AuthKey.p8")).read()
token = jwt.encode(
    {"iss": os.environ["ISSUER"], "iat": int(time.time()), "exp": int(time.time()) + 1200, "aud": "appstoreconnect-v1"},
    key, algorithm="ES256", headers={"kid": os.environ["KEY_ID"]})


def api(method, path, body=None):
    req = urllib.request.Request(
        "https://api.appstoreconnect.apple.com" + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}


def fail(msg):
    print("::error::" + msg[:600])
    raise SystemExit(1)


# 1. Certificate: the same private key every build, so the same certificate can be reused.
import datetime, hashlib, hmac
from Crypto.PublicKey import RSA


class _Stream:  # deterministic random bytes from a secret seed (HMAC-SHA256 counter mode)
    def __init__(self, seed):
        self.seed, self.n, self.buf = seed, 0, b""

    def __call__(self, k):
        while len(self.buf) < k:
            self.n += 1
            self.buf += hmac.new(self.seed, self.n.to_bytes(8, "big"), hashlib.sha256).digest()
        out, self.buf = self.buf[:k], self.buf[k:]
        return out


seed = hmac.new(key.strip().encode(), b"abg-apple-distribution-v1", hashlib.sha256).digest()
pkey = serialization.load_pem_private_key(RSA.generate(2048, randfunc=_Stream(seed)).export_key("PEM"), password=None)
my_n = pkey.public_key().public_numbers().n
soon = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")

st, lst = api("GET", "/v1/certificates?filter[certificateType]=DISTRIBUTION,IOS_DISTRIBUTION&limit=50")
cert_id = cert = None
for c in lst.get("data", []):
    a = c["attributes"]
    try:
        x = x509.load_der_x509_certificate(base64.b64decode(a.get("certificateContent") or ""))
    except Exception:
        continue
    if x.public_key().public_numbers().n == my_n and (a.get("expirationDate") or "") > soon:
        cert_id, cert = c["id"], x
        print("::notice::Reusing Apple Distribution certificate %s (expires %s)." % (cert_id, a.get("expirationDate")))
        break

if cert_id is None:
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ABG GitHub builds"),
                                    x509.NameAttribute(NameOID.COUNTRY_NAME, "US")]))
           .sign(pkey, hashes.SHA256()))
    create = {"data": {"type": "certificates", "attributes": {"certificateType": "DISTRIBUTION",
              "csrContent": csr.public_bytes(serialization.Encoding.PEM).decode()}}}
    status, res = api("POST", "/v1/certificates", create)
    if status == 409:
        certs = sorted(lst.get("data", []), key=lambda c: c["attributes"].get("expirationDate") or "")
        if not certs:
            fail("Apple refused a new certificate: " + json.dumps(res)[:400])
        old = certs[0]
        print("::notice::Certificate limit reached; revoking the oldest distribution certificate once (%s, expires %s)." % (old["id"], old["attributes"].get("expirationDate")))
        dst, dres = api("DELETE", "/v1/certificates/" + old["id"])
        if dst not in (200, 204):
            fail("Could not revoke %s (HTTP %s): %s" % (old["id"], dst, json.dumps(dres)[:200]))
        for wait in (0, 10, 20, 30, 45):  # Apple can take a moment to free the slot
            time.sleep(wait)
            status, res = api("POST", "/v1/certificates", create)
            if status != 409:
                break
    if status not in (200, 201):
        fail("Apple refused a new certificate (HTTP %s): %s" % (status, json.dumps(res)[:400]))
    cert_id = res["data"]["id"]
    cert = x509.load_der_x509_certificate(base64.b64decode(res["data"]["attributes"]["certificateContent"]))
    print("::notice::Created Apple Distribution certificate %s. Later builds will reuse it." % cert_id)
open(os.path.join(TMP, "signing.p12"), "wb").write(pkcs12.serialize_key_and_certificates(
    b"abg", pkey, cert, None,
    serialization.PrivateFormat.PKCS12.encryption_builder().kdf_rounds(50000)
    .key_cert_algorithm(pkcs12.PBES.PBESv1SHA1And3KeyTripleDESCBC).hmac_hash(hashes.SHA1())
    .build(P12_PASS.encode())))  # older format: macOS keychain can't read the newer default

# 2. Provisioning profiles: one for the app, one for the home screen widget.
def bundle_id_for(identifier, name, create):
    st, ids = api("GET", "/v1/bundleIds?filter[identifier]=" + identifier)
    match = [b for b in ids.get("data", []) if b["attributes"]["identifier"] == identifier]
    if match:
        return match[0]["id"]
    if not create:
        fail("Bundle ID %s is not registered in the Apple Developer account." % identifier)
    st, res = api("POST", "/v1/bundleIds", {"data": {"type": "bundleIds",
        "attributes": {"identifier": identifier, "name": name, "platform": "IOS"}}})
    if st not in (200, 201):
        fail("Apple refused to register %s (HTTP %s): %s" % (identifier, st, json.dumps(res)[:400]))
    print("::notice::Registered bundle ID %s." % identifier)
    return res["data"]["id"]


def make_profile(bundle_ref, name, filename):
    st, profs = api("GET", "/v1/profiles?filter[name]=" + urllib.request.quote(name) + "&limit=50")
    keep = None
    for p in profs.get("data", []):
        a = p["attributes"]
        if keep is None and a.get("profileState") == "ACTIVE" and (a.get("expirationDate") or "") > soon:
            cst, cs = api("GET", "/v1/profiles/%s/certificates?limit=50" % p["id"])
            if any(c["id"] == cert_id for c in cs.get("data", [])):
                keep = p
                continue
        api("DELETE", "/v1/profiles/" + p["id"])
    if keep is not None:
        attrs = keep["attributes"]
        print("::notice::Reusing provisioning profile %s." % name)
    else:
        st, res = api("POST", "/v1/profiles", {"data": {
            "type": "profiles",
            "attributes": {"name": name, "profileType": "IOS_APP_STORE"},
            "relationships": {
                "bundleId": {"data": {"type": "bundleIds", "id": bundle_ref}},
                "certificates": {"data": [{"type": "certificates", "id": cert_id}]}}}})
        if st not in (200, 201):
            fail("Apple refused the provisioning profile %s (HTTP %s): %s" % (name, st, json.dumps(res)[:400]))
        attrs = res["data"]["attributes"]
    open(os.path.join(TMP, filename), "wb").write(base64.b64decode(attrs["profileContent"]))
    return attrs["uuid"]


app_uuid = make_profile(bundle_id_for(BUNDLE, "Anxious Black Girls", False), PROFILE_NAME, "profile.mobileprovision")
widget_uuid = make_profile(bundle_id_for(BUNDLE + ".widget", "Anxious Black Girls Widget", True),
                           "ABG Widget App Store (GitHub builds)", "widget.mobileprovision")
open(os.path.join(TMP, "profile_uuid.txt"), "w").write(app_uuid)
open(os.path.join(TMP, "widget_uuid.txt"), "w").write(widget_uuid)

with open(os.environ["GITHUB_OUTPUT"], "a") as out:
    out.write("profile_uuid=%s\nwidget_uuid=%s\n" % (app_uuid, widget_uuid))
print("::notice::Signing ready: Apple Distribution certificate %s, app profile %s, widget profile %s." % (cert_id, app_uuid, widget_uuid))
