#!/usr/bin/env bash
# cronのバックアップ
#   crontab を crontab.backup に書き出し、そのファイルだけをコミットして push する。
#   ~/sh にほかの未コミットの変更があっても止まらないよう、git pull (本番は pull.rebase=true で、
#   関係ない変更があるだけで失敗する) は使わず、fetch と fast-forward のマージで追いつく。
#   失敗したら Discord に通知する (cron の出力はどこにも残らないため)。
SCRIPT_DIR=/home/swirhen/sh
BACKUP_FILE=crontab.backup
WEBHOOK_CONF="${SCRIPT_DIR}/discord_webhook_url"
DISCORD_TARGET="${DISCORD_TARGET:-bot-open}"

# Discord へメッセージを投稿する (data_backup.sh と同じ形式)
discord_post() {
    local webhook_url payload
    [ -f "${WEBHOOK_CONF}" ] || return 0
    webhook_url=$(awk -v target="${DISCORD_TARGET}" '$1 == target {print $2; exit}' "${WEBHOOK_CONF}")
    [ -n "${webhook_url}" ] || return 0
    payload=$(python3 -c 'import json,sys; print(json.dumps({"content": sys.argv[1][:2000]}))' "$1")
    curl -s -S -H "Content-Type: application/json" -X POST -d "${payload}" "${webhook_url}" > /dev/null
}

fail() {
    echo "$1" >&2
    discord_post ":warning: [$(hostname)] crontab のバックアップに失敗しました
$1"
    exit 1
}

cd "${SCRIPT_DIR}" || fail "${SCRIPT_DIR} に移動できません"

# crontab.backup は毎回作り直すので、前回の失敗で残った変更は捨てる (取り込むときに邪魔をしないように)
git checkout -q -- "${BACKUP_FILE}" 2>/dev/null

# リモートの最新に追いつく
out=$(git fetch -q origin 2>&1) || fail "git fetch に失敗: ${out}"
behind=$(git rev-list --count 'HEAD..@{u}' 2>&1) || fail "追跡ブランチとの差を確認できません: ${behind}"
ahead=$(git rev-list --count '@{u}..HEAD' 2>&1) || fail "追跡ブランチとの差を確認できません: ${ahead}"
if [ "${behind}" -gt 0 ] && [ "${ahead}" -gt 0 ]; then
    # 手元とリモートの履歴が分かれている (push に失敗した後にリモートが進んだ)。
    # rebase は追跡中のファイルに未コミットの変更があると動かないので、そのときは手動に任せる
    if git diff --quiet && git diff --cached --quiet; then
        if ! out=$(git rebase -q '@{u}' 2>&1); then
            git rebase --abort > /dev/null 2>&1
            fail "手元とリモートの履歴が分かれており、rebase に失敗しました。手動で同期してください: ${out}"
        fi
    else
        fail "手元とリモートの履歴が分かれています (手元 ${ahead} 件・リモート ${behind} 件)。未コミットの変更があるため自動で rebase できません。手動で同期してください。"
    fi
elif [ "${behind}" -gt 0 ]; then
    # 手元の未コミットの変更と重なる変更が入ってくる場合は、git merge 自身が上書きを拒否する
    out=$(git merge -q --ff-only '@{u}' 2>&1) || fail "リモートの変更を取り込めません (手元の未コミットの変更と重なっている可能性があります): ${out}"
fi

# バックアップを書き出し、変わっていればそのファイルだけをコミットする
crontab -l > "${BACKUP_FILE}" || fail "crontab -l に失敗"
if ! git diff --quiet -- "${BACKUP_FILE}"; then
    out=$(git commit -q -m 'crontab backup' -- "${BACKUP_FILE}" 2>&1) || fail "git commit に失敗: ${out}"
fi

# 未 push のコミット (今回の分・前回 push に失敗した分) があれば push する
ahead=$(git rev-list --count '@{u}..HEAD' 2>/dev/null || echo 0)
if [ "${ahead}" -gt 0 ]; then
    out=$(git push -q origin master 2>&1) || fail "git push に失敗 (次回の実行で再送します): ${out}"
fi
