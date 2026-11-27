#!/bin/bash
# Vast.ai provisioning script: installs the Reverie app into WanGP on Vast's official Wan2GP image.
# Set the template's PROVISIONING_SCRIPT to the raw URL of this file. Optional env vars:
#   REVERIE_REPO  git URL of this plugin (default below)
#   REVERIE_REF   branch / tag to install (default: main)
# No models are installed or downloaded here: you add the ones you want in Reverie's Models tab.
set -euo pipefail

WANGP_DIR="${WORKSPACE:-/workspace}/Wan2GP"
PLUGIN_ID="wan2gp-reverie"
PLUGIN_DIR="${WANGP_DIR}/plugins/${PLUGIN_ID}"
REPO="${REVERIE_REPO:-https://github.com/labax/wan2gp-reverie}"
REF="${REVERIE_REF:-main}"
CONFIG="${WANGP_DIR}/wgp_config.json"

echo "[reverie] waiting for WanGP in ${WANGP_DIR}"
for _ in $(seq 1 120); do [[ -f "${WANGP_DIR}/wgp.py" ]] && break; sleep 5; done
[[ -f "${WANGP_DIR}/wgp.py" ]] || { echo "[reverie] WanGP not found in ${WANGP_DIR}"; exit 1; }

if [[ -d "${PLUGIN_DIR}/.git" ]]; then
    echo "[reverie] updating ${PLUGIN_DIR} to ${REF}"
    git -C "${PLUGIN_DIR}" fetch --depth 1 origin "${REF}"
    git -C "${PLUGIN_DIR}" checkout -q FETCH_HEAD
else
    echo "[reverie] cloning ${REPO} (${REF})"
    rm -rf "${PLUGIN_DIR}"
    git clone --depth 1 --branch "${REF}" "${REPO}" "${PLUGIN_DIR}"
fi

# Enable the plugin in WanGP's config. On a fresh instance the config only exists after WanGP's
# first start, so a small background job waits for it, enables Reverie and restarts WanGP once.
cat > /opt/reverie-enable.sh <<EOF
#!/bin/bash
CONFIG="${CONFIG}"
for _ in \$(seq 1 720); do [[ -s "\$CONFIG" ]] && break; sleep 5; done
[[ -s "\$CONFIG" ]] || exit 1
changed=\$(/venv/main/bin/python - "\$CONFIG" "${PLUGIN_ID}" <<'PY'
import json, sys
path, plugin = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as f:
    config = json.load(f)
enabled = config.get("enabled_plugins")
if enabled is None or plugin in enabled:
    print("no")  # no list means every plugin is enabled
else:
    config["enabled_plugins"] = enabled + [plugin]
    with open(path, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=4)
    print("yes")
PY
)
if [[ "\$changed" == "yes" ]]; then
    echo "[reverie] enabled ${PLUGIN_ID}; restarting WanGP"
    supervisorctl restart wan2gp
fi
EOF
chmod +x /opt/reverie-enable.sh
nohup setsid /opt/reverie-enable.sh > /var/log/reverie-enable.log 2>&1 < /dev/null &
echo "[reverie] installed; WanGP will show Reverie in its app bar (or open /reverie/ on the WanGP URL)"
