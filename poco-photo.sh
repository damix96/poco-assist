#!/bin/bash
set -euo pipefail

CAM_ARG="${1:-back}"
OUT_ARG="${2:-}"
STAMP="$(date +%Y%m%d-%H%M%S)"
INBOX="$HOME/poco-assist/workspace/inbox"
mkdir -p "$INBOX"

capture_one() {
  local side="$1"
  local out="$2"
  local cam_name=""
  if [ "$side" = "front" ]; then
    cam_name="/base/soc@0/cci@ac4a000/i2c-bus@0/camera@2d"
  else
    cam_name="/base/soc@0/cci@ac4a000/i2c-bus@0/camera@10"
  fi
  mkdir -p "$(dirname "$out")"
  timeout 20 gst-launch-1.0 -q -e \
    libcamerasrc camera-name="$cam_name" ! identity eos-after=15 ! videoconvert ! jpegenc quality=90 ! \
    multifilesink location="$out" >/dev/null 2>&1
  [ -s "$out" ] || { echo "ERROR: failed to capture $side photo" >&2; exit 1; }
  echo "$out"
}

case "$CAM_ARG" in
  front)
    capture_one front "${OUT_ARG:-$INBOX/poco-front-$STAMP.jpg}"
    ;;
  back|rear)
    capture_one back "${OUT_ARG:-$INBOX/poco-back-$STAMP.jpg}"
    ;;
  both)
    capture_one back "$INBOX/poco-back-$STAMP.jpg"
    capture_one front "$INBOX/poco-front-$STAMP.jpg"
    ;;
  /*)
    # Backwards-compatible: first arg is an output path -> rear camera
    capture_one back "$CAM_ARG"
    ;;
  *)
    echo "Usage: poco-photo [back|front|both] [output.jpg]" >&2
    exit 2
    ;;
esac
