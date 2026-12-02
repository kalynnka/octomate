#!/bin/sh

source_path=$1
mount_parent=$2
mount_path=$3

mkdir -p "$mount_parent" &&
{
    [ ! -e "$mount_path" ] && ln -sn "$source_path" "$mount_path" 2>/dev/null ||
        [ "$(readlink "$mount_path")" = "$source_path" ]
} &&
    cd "$mount_path" &&
    pwd -P
