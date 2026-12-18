#!/bin/sh
# Startup self-check: the bridge needs Node and model-backends, PDF rendering needs soffice.
# Reports every missing piece, then refuses to start; otherwise runs the container's command.
missing=0
if ! command -v node >/dev/null 2>&1; then
    echo "self-check: Node is missing (needed to run the model-backends bridge)" >&2
    missing=1
elif ! (cd /app && node --input-type=module -e 'await import("model-backends")') >/dev/null 2>&1; then
    echo "self-check: the model-backends package is missing or broken (npm ci should install it)" >&2
    missing=1
fi
if ! command -v soffice >/dev/null 2>&1; then
    echo "self-check: soffice (LibreOffice) is missing (needed to render PDFs)" >&2
    missing=1
fi
if [ "$missing" -ne 0 ]; then
    echo "self-check: failed; rebuild the image (see docs/DEPLOY.md)" >&2
    exit 1
fi
exec "$@"
