# ilo4-fan-control

HPE ProLiant DL160 Gen9 の iLO 4 でファン速度を設定するスクリプトです。
iLO のリセット、SSH ログイン、`fan info` の確認、`fan p N max SPEED` を自動で行います。

`fan` コマンドが使える iLO 4 が必要です（iLO 4 2.73 で確認）。
Windows / Linux / macOS で動きます（SSH は paramiko を使うため `ssh` コマンドは不要です）。

## セットアップ

[uv](https://docs.astral.sh/uv/) を使います。依存関係は `pyproject.toml` と `uv.lock` で固定しています。

```bash
uv sync
```

## 使い方

```bash
uv run ilo_fan.py run    --ip 192.168.0.14 --user USER --speed 64
uv run ilo_fan.py status --ip 192.168.0.14 --user USER
```

- `--password` を省くとプロンプトで入力できます（シェルの履歴に残らないのでおすすめです）。
- `--speed` は 0〜255 のファン上限です。高負荷でもこの値を超えないので、温度に注意してください。
- `--speed` を省くと `fan info` の確認だけで終わります。
- そのほかのオプションは `uv run ilo_fan.py run --help` を見てください。

## 注意

iLO 4 の SSH は SHA-1 系の方式（`diffie-hellman-group14-sha1` / `ssh-rsa`）しか使えません。
paramiko 4 以降はこれらを削除しているため、`paramiko<4` に固定しています。
