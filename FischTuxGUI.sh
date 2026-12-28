#!/bin/bash

echo "Hello! You ran the GUI Program in your Terminal, this is used to debug the macro. You can use this to see some useful stuff."
source $PWD/bin/activate
# Load KDE's Breeze plugin against the same Qt libraries bundled with PySide6.
# Without this, the plugin is discovered but silently rejected due to ABI
# mismatch and Qt falls back to Fusion.
QT_LIB_DIR=$(find "$PWD/lib" -path '*/PySide6/Qt/lib' -type d -print -quit)
if [ -n "$QT_LIB_DIR" ]; then
    export LD_LIBRARY_PATH="$QT_LIB_DIR${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
if [ -d /usr/lib/x86_64-linux-gnu/qt6/plugins ]; then
    export QT_PLUGIN_PATH="/usr/lib/x86_64-linux-gnu/qt6/plugins${QT_PLUGIN_PATH:+:$QT_PLUGIN_PATH}"
fi
python3 $PWD/etc/gui.py
