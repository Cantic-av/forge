#!/bin/zsh
# Installe ou met à jour l'API FORGE sur le VPS (fitness.cantic.co), depuis ce dossier. 19/12/2026.
# Copie datée de tout fichier remplacé, jamais de suppression. La clé API n'est jamais affichée :
# elle est recopiée de /etc/ccos/secrets.env vers /etc/forge-api/env (root, 600) si ce fichier manque.
set -euo pipefail
ICI=${0:A:h}
VPS=${FORGE_VPS:-ccos-vps}
D=$(date +%Y%m%d-%H%M%S)
TMP=/tmp/forge-api-$$
python3 -m py_compile "$ICI/forge_api.py"
ssh "$VPS" "mkdir -p $TMP"
scp -q "$ICI/forge_api.py" "$ICI/forge-api.service" "$VPS:$TMP/"
ssh "$VPS" "sudo bash -s" <<DISTANT
set -euo pipefail
mkdir -p /opt/forge-api /etc/forge-api
chmod 755 /opt/forge-api; chmod 700 /etc/forge-api
[ -x /opt/forge-api/venv/bin/python ] || python3 -m venv /opt/forge-api/venv
/opt/forge-api/venv/bin/pip install -q --upgrade pip anthropic >/dev/null
for f in forge_api.py; do [ -f /opt/forge-api/\$f ] && cp -p /opt/forge-api/\$f /opt/forge-api/\$f.bak-$D; install -m 644 -o root -g root $TMP/\$f /opt/forge-api/\$f; done
[ -f /etc/systemd/system/forge-api.service ] && cp -p /etc/systemd/system/forge-api.service /etc/forge-api/forge-api.service.bak-$D
install -m 644 -o root -g root $TMP/forge-api.service /etc/systemd/system/forge-api.service
if [ ! -s /etc/forge-api/env ]; then
  umask 077
  awk 'index(\$0,"CCOS_ANTHROPIC_KEY=")==1{print "ANTHROPIC_API_KEY=" substr(\$0,20)}' /etc/ccos/secrets.env > /etc/forge-api/env
  chmod 600 /etc/forge-api/env
fi
grep -q '^ANTHROPIC_API_KEY=.' /etc/forge-api/env || { echo "clé absente de /etc/forge-api/env"; exit 1; }
rm -rf $TMP
systemctl daemon-reload
systemctl enable forge-api >/dev/null 2>&1
systemctl restart forge-api
sleep 2
systemctl is-active forge-api
curl -s -H 'X-Forge: 1' http://127.0.0.1:3260/api/sante; echo
/opt/forge-api/venv/bin/python -c 'import anthropic; print("anthropic", anthropic.__version__)'
DISTANT
