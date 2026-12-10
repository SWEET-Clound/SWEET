#!/usr/bin/env bash
set -euo pipefail
umask 077

gpg_command=(gpg --no-options --batch --no-tty)

checksum() {
    local digest
    digest=$(sha256sum < "$1") || return
    printf '%s\n' "${digest%% *}"
}

archive_matches() {
    local cipher_digest
    cipher_digest=$(checksum "$archive/wal.gpg") || return 1
    printf '%s\n%s\n' "$source_digest" "$cipher_digest" | cmp -s -- "$archive/checksums" -
}

case "${1:-}:$#" in
    archive:4)
        source_digest=$(checksum "$2")
        archive=$3
        parent=$(dirname -- "$archive")
        if [[ ! -e "$archive" && ! -L "$archive" ]]; then
            temporary=$(mktemp -d -- "$archive.part.XXXXXX")
            trap 'rm -f -- "$temporary/wal.gpg" "$temporary/checksums"; [[ ! -d "$temporary" ]] || rmdir -- "$temporary"' EXIT
            "${gpg_command[@]}" --encrypt --recipient-file "$4" --output - < "$2" > "$temporary/wal.gpg"
            cipher_digest=$(checksum "$temporary/wal.gpg")
            printf '%s\n%s\n' "$source_digest" "$cipher_digest" > "$temporary/checksums"
            # The staging directory is a sibling, so publication is a same-filesystem rename.
            mv -nT -- "$temporary" "$archive"
        fi
        if ! archive_matches; then
            echo "Existing WAL archive is damaged or differs from the source." >&2
            exit 1
        fi
        # A retry also flushes the archive before PostgreSQL can recycle its WAL.
        sync -f -- "$parent"
        ;;
    restore:3)
        archive=$2
        destination=$3
        [[ -f "$archive/wal.gpg" && -f "$archive/checksums" ]] || exit 1
        if ! IFS= read -r source_digest < "$archive/checksums" ||
            [[ ! "$source_digest" =~ ^[a-f0-9]{64}$ ]] || ! archive_matches; then
            echo "WAL archive checksum manifest or ciphertext is invalid." >&2
            exit 1
        fi
        temporary=$(mktemp -- "$destination.part.XXXXXX")
        trap 'rm -f -- "$temporary"' EXIT
        status=$("${gpg_command[@]}" --status-fd 3 --output - --decrypt -- "$archive/wal.gpg" 3>&1 > "$temporary")
        if ! grep -Fxq '[GNUPG:] DECRYPTION_OKAY' <<< "$status" || [[ $(checksum "$temporary") != "$source_digest" ]]; then
            echo "WAL decryption or checksum verification failed." >&2
            exit 1
        fi
        mv -T -- "$temporary" "$destination"
        ;;
    *)
        echo "Usage: encrypted-wal.sh archive WAL_FILE ARCHIVE_DIR RECIPIENT_PUBLIC_KEY | restore ARCHIVE_DIR WAL_FILE" >&2
        exit 2
        ;;
esac
