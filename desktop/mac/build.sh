#!/usr/bin/env bash
# Build the PAL Mac app on the Mac mini (ssh minipro) and bring back PAL-mac.zip.
#   ./build.sh            build + sign (Apple Development) -> out/PAL-mac.zip
#   ./build.sh install    also put it in the mini's /Applications and start it
# Signed with the team's Apple Development certificate from the mini's build
# keychain; not notarized (no Developer ID yet), so a downloaded copy needs
# "Open anyway" once in System Settings → Privacy & Security.
set -euo pipefail
cd "$(dirname "$0")"
REMOTE=${MAC_HOST:-minipro}
W=/Volumes/Dock/apple-builds/pal-mac
mkdir -p out
# The PAL window is the phone app's satellite screen: build mobile/www here
# (it bundles rpi/web) and ship it inside the app.
( cd ../../mobile && npm run build >/dev/null )
rm -rf PALDesktop/Web && cp -R ../../mobile/www PALDesktop/Web
ssh "$REMOTE" "mkdir -p $W/src"
rsync -a --delete --exclude out --exclude '*.xcodeproj' ./ "$REMOTE:$W/src/"
ssh "$REMOTE" bash -s <<REMOTE_EOF
set -eo pipefail
export PATH=/opt/homebrew/bin:\$PATH LANG=en_US.UTF-8
cd $W/src
xcodegen generate --quiet
KC=\$HOME/Library/Keychains/itokire-build.keychain-db
security unlock-keychain -p "\$(cat ~/.itokire_signing/pass)" "\$KC"
security set-keychain-settings "\$KC"
rm -rf $W/dd $W/PAL-mac.zip
xcodebuild -project PALDesktop.xcodeproj -scheme PALDesktop -configuration Release \
  -destination 'generic/platform=macOS' -derivedDataPath $W/dd \
  OTHER_CODE_SIGN_FLAGS="--keychain \$KC --timestamp=none" build -quiet
APP=$W/dd/Build/Products/Release/PAL.app
codesign --verify --deep --strict "\$APP"
codesign -dvv "\$APP" 2>&1 | grep -E '^(Authority|TeamIdentifier|Identifier)=' | head -3
ditto -c -k --keepParent "\$APP" $W/PAL-mac.zip
if [ "${1:-}" = install ]; then
  pkill -x PAL 2>/dev/null || true
  rm -rf /Applications/PAL.app && ditto "\$APP" /Applications/PAL.app
  open /Applications/PAL.app
  echo "installed in /Applications"
fi
REMOTE_EOF
scp -q "$REMOTE:$W/PAL-mac.zip" out/PAL-mac.zip
ls -la out/PAL-mac.zip
