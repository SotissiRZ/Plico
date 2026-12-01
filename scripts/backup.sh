#!/bin/sh
# Sauvegarde quotidienne de Plico : la base (pg_dump) et les PDF, dans ./backups sur le serveur.
# Les fichiers de plus de BACKUP_KEEP_DAYS jours sont supprimés.
#
# Important : une sauvegarde sur le même serveur ne protège pas d'une panne de ce serveur.
# Copie aussi ./backups ailleurs (stockage objet, autre machine) : voir le README.
set -eu
KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
mkdir -p /backups

while true; do
    stamp="$(date +%Y-%m-%d_%H%M)"
    if pg_dump --format=custom --file="/backups/plico-db-$stamp.dump.tmp" \
        && tar -czf "/backups/plico-pdfs-$stamp.tar.gz.tmp" -C /data pdfs; then
        # Renommés une fois complets : un fichier sans .tmp est toujours une sauvegarde entière.
        mv "/backups/plico-db-$stamp.dump.tmp" "/backups/plico-db-$stamp.dump"
        mv "/backups/plico-pdfs-$stamp.tar.gz.tmp" "/backups/plico-pdfs-$stamp.tar.gz"
        echo "Sauvegarde $stamp terminée"
    else
        echo "Sauvegarde $stamp ÉCHOUÉE" >&2
        rm -f /backups/*.tmp
    fi
    find /backups -type f -mtime +"$KEEP_DAYS" -delete
    sleep 86400
done
