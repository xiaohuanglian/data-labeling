#!/bin/bash
cd "$(dirname "$0")"
set -e
pip3 install -r requirements.txt
PORT=8780 python3 app.py
