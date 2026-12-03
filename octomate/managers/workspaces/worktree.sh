#!/bin/sh
set -eu

source_path=$(cd "$1" && pwd -P)
destination=$(cd "$2" && pwd -P)
ref=$3

version=$(git version)
version=${version#git version }
major=${version%%.*}
minor=${version#*.}
minor=${minor%%.*}
if [ "$major" -lt 2 ] || { [ "$major" -eq 2 ] && [ "$minor" -lt 48 ]; }; then
    echo 'Worktree mode requires Git 2.48 or newer in every participating habitat' >&2
    exit 1
fi

if [ "$(git -C "$source_path" rev-parse --show-toplevel)" != "$source_path" ]; then
    echo 'The source volume must contain a Git repository at its root' >&2
    exit 1
fi
common=$(git -C "$source_path" rev-parse --path-format=absolute --git-common-dir)
case "$common" in
    "$source_path"/*) ;;
    *)
        echo 'The shared Git directory must be inside the mounted source volume' >&2
        exit 1
        ;;
esac
case "$destination/" in
    "$source_path/"*)
        echo 'The destination volume must be outside the source repository' >&2
        exit 1
        ;;
esac

if [ -e "$destination/.git" ]; then
    if [ ! -f "$destination/.git" ] ||
        [ "$(git -C "$destination" rev-parse --show-toplevel)" != "$destination" ] ||
        [ "$(git -C "$destination" rev-parse --path-format=absolute --git-common-dir)" != "$common" ]; then
        echo 'The destination is not a worktree of the selected source repository' >&2
        exit 1
    fi
    exit 0
fi

commit=$(git -C "$source_path" rev-parse --verify --end-of-options "$ref^{commit}")
git -C "$source_path" worktree add --detach --relative-paths -- "$destination" "$commit"
