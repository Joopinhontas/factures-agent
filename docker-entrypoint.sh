#!/bin/sh
# Ensures data subdirectories exist at startup (volume mount can arrive empty)
mkdir -p /app/data/pdfs /app/data/reports /app/data/to_upload
exec "$@"
