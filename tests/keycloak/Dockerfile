# Keycloak with the test realm built in, for tests/oidc.py and tests/login.py.
#
# Copied in rather than bind-mounted, so the image works on a remote Docker
# host, where a bind mount would name a path on that host instead of here.
# Imported at every start (`--import-realm`), so each run begins from the
# realm as the file describes it.
FROM quay.io/keycloak/keycloak:26.7
COPY oxbrook-realm.json /opt/keycloak/data/import/
