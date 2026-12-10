#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ ${1:-} == base-* && $OSTYPE != linux* ]]; then
    echo "Run physical backups and restores with native Linux PostgreSQL tools." >&2
    exit 2
fi

if [[ ${1:-} != base-restore && ! ${PGSERVICE:-} =~ ^[A-Za-z0-9_.-]+$ ]]; then
    echo "Set PGSERVICE to a PostgreSQL service name." >&2
    exit 2
fi

gpg_command=(gpg --no-options --batch --no-tty)

require_decryption_status() {
    if ! grep -Fxq '[GNUPG:] DECRYPTION_OKAY' <<< "$1"; then
        echo "The archive did not decrypt successfully." >&2
        return 1
    fi
}

remove_staged_cluster() {
    local resolved
    [[ -d "$temporary" ]] || return 0
    resolved=$(realpath -e -- "$temporary")
    [[ "$resolved" == "$parent"/.memory-base-restore.* && "$resolved" == "$temporary" ]] || return 1
    rm -rf -- "$resolved"
}

case "${1:-}:$#" in
    backup:3|base-backup:3)
        archive=$2
        recipient=$3
        temporary=$(mktemp -- "$archive.part.XXXXXX")
        trap 'rm -f -- "$temporary"' EXIT
        if [[ "$1" == base-backup ]]; then
            producer=(pg_basebackup --format=tar --pgdata=- --wal-method=none
                --compress=client-gzip --manifest-checksums=SHA256)
        else
            producer=(pg_dump --format=custom)
        fi
        "${producer[@]}" --dbname="service=$PGSERVICE" --no-password |
            "${gpg_command[@]}" --encrypt --recipient-file "$recipient" --output - > "$temporary"
        ln -T -- "$temporary" "$archive"
        sync -f -- "$(dirname -- "$archive")"
        ;;
    restore:2)
        staging=$(mktemp -d)
        staged_archive=$staging/archive.gpg
        trap 'rm -f -- "$staged_archive"; rmdir -- "$staging"' EXIT
        cp -- "$2" "$staged_archive"
        # Verify a private copy before allowing the restore to open a database connection.
        status=$("${gpg_command[@]}" --status-fd 1 --output /dev/null --decrypt -- "$staged_archive")
        require_decryption_status "$status"
        "${gpg_command[@]}" --output - --decrypt -- "$staged_archive" |
            pg_restore --dbname="service=$PGSERVICE" --no-password --single-transaction --exit-on-error
        ;;
    base-restore:3)
        parent=$(realpath -e -- "$(dirname -- "$3")")
        destination="$parent/$(basename -- "$3")"
        if [[ -e "$destination" || -L "$destination" ]]; then
            echo "The recovery data directory must not exist." >&2
            exit 1
        fi
        temporary=$(mktemp -d -- "$parent/.memory-base-restore.XXXXXX")
        trap remove_staged_cluster EXIT
        status=$(
            {
                "${gpg_command[@]}" --status-fd 3 --output - --decrypt -- "$2" |
                    tar --extract --gzip --file=- --directory="$temporary" --no-same-owner --no-same-permissions
            } 3>&1
        )
        require_decryption_status "$status"
        pg_verifybackup --no-parse-wal "$temporary"
        mv -nT -- "$temporary" "$destination"
        if [[ -d "$temporary" ]]; then
            echo "The recovery data directory already exists." >&2
            exit 1
        fi
        sync -f -- "$parent"
        ;;
    *)
        echo "Usage: encrypted-backup.sh backup|base-backup ARCHIVE RECIPIENT_PUBLIC_KEY" >&2
        echo "       encrypted-backup.sh restore ARCHIVE | base-restore ARCHIVE DATA_DIRECTORY" >&2
        exit 2
        ;;
esac
