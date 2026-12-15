#!/usr/bin/env bash
# Builds the Fridgemate KUMA evaluation image (macOS/Linux/Git Bash). Run from anywhere: bash kuma/build.sh
# 1. builds the Java bridge JAR, 2. copies it to course-demo/my-agent.jar,
# 3. stages the Python agent into course-demo/fridgemate, 4. builds the Docker image.
set -euo pipefail
kuma="$(cd "$(dirname "$0")" && pwd)"
repo="$(dirname "$kuma")"
demo="$kuma/course-demo"

mvn -q -f "$kuma/fridgemate-eval/pom.xml" package
cp "$kuma/fridgemate-eval/target/my-agent.jar" "$demo/my-agent.jar"

rm -rf "$demo/fridgemate"
mkdir -p "$demo/fridgemate" "$demo/results"
cp "$repo/pyproject.toml" "$demo/fridgemate/"
cp -r "$repo/server" "$repo/cli" "$demo/fridgemate/"
find "$demo/fridgemate" -name __pycache__ -type d -prune -exec rm -rf {} +

docker build -t java-agent-eval:course "$demo"
echo "Built image java-agent-eval:course"
