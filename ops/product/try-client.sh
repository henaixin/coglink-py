#!/usr/bin/env bash
# CogLink Client self-check. Uses a throwaway HOME next to this file so it never
# touches the real ~/.config/coglink. ASCII only.
cd "$(dirname "$0")"
export HOME="$PWD/home"
mkdir -p "$HOME/.config/coglink"
cp client.yaml "$HOME/.config/coglink/client.yaml"
exec ./bin/coglink-client doctor
