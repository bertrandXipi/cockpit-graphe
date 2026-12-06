#!/bin/sh
# Pose le serveur cockpit-graphe en service permanent (relancé au démarrage du Mac et s'il s'arrête).
# Retrait : launchctl unload ~/Library/LaunchAgents/com.bertrand.cockpit-graphe.plist && rm ce fichier.
set -e
ICI=$(cd "$(dirname "$0")" && pwd)
CIBLE=~/Library/LaunchAgents/com.bertrand.cockpit-graphe.plist
# un serveur lancé à la main sur 8785 (depuis une session) laisse la place au service
P=$(lsof -tiTCP:8785 -sTCP:LISTEN 2>/dev/null || true)
[ -n "$P" ] && lsof -p "$P" | grep -q "cwd.*cockpit-graphe" && kill "$P" && sleep 1
launchctl unload "$CIBLE" 2>/dev/null || true
sed "s#__HOME__#$HOME#g" "$ICI/com.bertrand.cockpit-graphe.plist" > "$CIBLE"
launchctl load "$CIBLE"
sleep 2
curl -s -o /dev/null -w "cockpit-graphe : http://127.0.0.1:8785 → HTTP %{http_code}\n" http://127.0.0.1:8785/
