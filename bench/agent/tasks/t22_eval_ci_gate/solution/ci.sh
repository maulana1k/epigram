#!/bin/sh
# What CI runs, from the project root.
set -e
epigram check
epigram eval support --baseline support@v1
