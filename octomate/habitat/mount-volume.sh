#!/bin/sh

source_path=$1
mount_parent=$2
mount_path=$3
link_target=../${source_path##*/}

mkdir -p "$mount_parent" &&
{
    if [ "$(readlink "$mount_path")" = "$source_path" ]; then
        ln -snf "$link_target" "$mount_path"
    else
        [ ! -e "$mount_path" ] && ln -sn "$link_target" "$mount_path" 2>/dev/null ||
            [ "$(readlink "$mount_path")" = "$link_target" ]
    fi
} &&
    cd "$mount_path" &&
    pwd -P
