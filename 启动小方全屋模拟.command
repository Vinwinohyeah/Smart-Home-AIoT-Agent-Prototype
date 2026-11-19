#!/bin/zsh
cd "${0:A:h}" || exit 1
exec .venv-home/bin/python wholehome/launch.py
