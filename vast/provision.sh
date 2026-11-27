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
# first start, so a small background job waits for WanGP to finish starting, enables Reverie and
# restarts WanGP once. Restarting while WanGP is still starting makes it think the start failed,
# and its next start is in Safe Mode with all user plugins off, so the job waits for the web UI.
cat > /opt/reverie-enable.sh <<EOF
#!/bin/bash
CONFIG="${CONFIG}"
LOG=/var/log/wan2gp.log
SUPERVISOR_CONF=/etc/supervisor/conf.d/wan2gp.conf

wait_for_wangp() {  # until WanGP's web UI answers (up to 30 minutes)
    for _ in \$(seq 1 360); do
        curl -s -o /dev/null --max-time 5 http://127.0.0.1:7860/ && return 0
        sleep 5
    done
    return 1
}

wait_for_wangp || { echo "[reverie] WanGP did not come up"; exit 1; }
[[ -s "\$CONFIG" ]] || { echo "[reverie] \$CONFIG not found"; exit 1; }
sleep 10  # let WanGP finish its startup bookkeeping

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

# WanGP's own Restart button exits with status 0. Make supervisor start it again in that case,
# otherwise WanGP stays down until someone runs "supervisorctl start wan2gp".
conf_changed=no
if [[ -f "\$SUPERVISOR_CONF" ]] && ! grep -q '^autorestart=true' "\$SUPERVISOR_CONF"; then
    if grep -q '^autorestart=' "\$SUPERVISOR_CONF"; then
        sed -i 's/^autorestart=.*/autorestart=true/' "\$SUPERVISOR_CONF"
    else
        sed -i '/^\[program:wan2gp\]/a autorestart=true' "\$SUPERVISOR_CONF"
    fi
    conf_changed=yes
fi

if [[ "\$conf_changed" == "yes" ]]; then
    echo "[reverie] wan2gp will restart after WanGP's own Restart button"
    supervisorctl reread
fi
if [[ "\$changed" == "yes" || "\$conf_changed" == "yes" ]]; then
    echo "[reverie] enabled ${PLUGIN_ID}; restarting WanGP"
    if [[ "\$conf_changed" == "yes" ]]; then supervisorctl update wan2gp; else supervisorctl restart wan2gp; fi
    sleep 15
    wait_for_wangp
    # Safety net: if WanGP still came up in Safe Mode, a second restart after a clean start fixes it.
    if tail -n 200 "\$LOG" 2>/dev/null | grep -q "ENTERING SAFE MODE"; then
        echo "[reverie] WanGP started in Safe Mode; restarting once more"
        sleep 10
        supervisorctl restart wan2gp
    fi
fi
echo "[reverie] done"
EOF
chmod +x /opt/reverie-enable.sh
nohup setsid /opt/reverie-enable.sh > /var/log/reverie-enable.log 2>&1 < /dev/null &
echo "[reverie] installed; WanGP will show Reverie in its app bar (or open /reverie/ on the WanGP URL)"
