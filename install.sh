#!/bin/sh
# Mobian ARM64, user service. Run in ~/poco-assist.
set -eu
umask 077
cd "$HOME/poco-assist"
mkdir -p state workspace assets bin "$HOME/.config/systemd/user"
[ -f workspace/opencode.json ] || sed "s|@PROJECT@|$PWD|g" opencode.home.json > workspace/opencode.json
fetch() {
    [ -s "$2" ] || { curl -fLsS --retry 3 "$1" -o "$2.part" && mv "$2.part" "$2"; }
}
fetch https://registry.npmjs.org/opencode-linux-arm64/-/opencode-linux-arm64-1.19.6.tgz assets/opencode.tgz
fetch https://bootstrap.pypa.io/pip/pip.pyz assets/pip.pyz
fetch https://alphacephei.com/vosk/models/vosk-model-small-ru-0.22.zip assets/ru.zip
giga=sherpa-onnx-nemo-ctc-giga-am-v2-russian-2025-04-19
mkdir -p "assets/$giga"
for file in model.int8.onnx tokens.txt LICENSE; do
    fetch "https://huggingface.co/csukuangfj/$giga/resolve/main/$file" "assets/$giga/$file"
done
for suffix in onnx onnx.json; do
    name="ru_RU-irina-medium.$suffix"
    fetch "https://huggingface.co/rhasspy/piper-voices/resolve/main/ru/ru_RU/irina/medium/$name" "assets/$name"
done
tar -xzf assets/opencode.tgz --strip-components=2 -C bin package/bin/opencode
[ -f assets/vosk-model-small-ru-0.22/am/final.mdl ] || unzip -oq assets/ru.zip -d assets
python3 assets/pip.pyz install --target deps -r requirements.txt --upgrade > assets/dependencies.log 2>&1
ipaddr=${POCO_IP:-127.0.0.1}
if [ ! -e state/service.env ]; then
    {
        echo "POCO_TOKEN=$(openssl rand -hex 32)"
        echo "OPENCODE_SERVER_PASSWORD=$(openssl rand -hex 32)"
        echo "POCO_HOST=$ipaddr"
        echo "POCO_URL=https://$ipaddr:8140"
        echo "POCO_MODEL="
        echo "POCO_STT=gigaam"
    } > state/service.env
fi
if ! grep -q '^POCO_MOBILE_TOKEN=' state/service.env; then
    echo "POCO_MOBILE_TOKEN=$(openssl rand -hex 32)" >> state/service.env
fi
if [ ! -e state/cert.pem ]; then
    openssl req -x509 -newkey rsa:2048 -nodes -days 825 -subj "/CN=poco-assist" \
        -addext "subjectAltName=IP:$ipaddr,IP:127.0.0.1,DNS:localhost" \
        -keyout state/key.pem -out state/cert.pem
fi
for unit in units/*.service; do
    install -m 644 "$unit" "$HOME/.config/systemd/user/"
done
systemctl --user daemon-reload
mkdir -p "$HOME/.local/share/applications"
sed "s|@PROJECT@|$PWD|g" poco-control.desktop.in > "$HOME/.local/share/applications/poco-control.desktop"
systemctl --user enable --now poco-opencode.service poco-assist.service
# Voice is switched on explicitly through the local Poco Assist control.
