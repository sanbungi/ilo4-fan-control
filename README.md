# ilo4-fan-control

HPE ProLiant DL160 Gen9 の iLO 4 でファン速度を設定するスクリプトです。
iLO のリセット、SSH ログイン、`fan info` の確認、`fan p N max SPEED` を自動で行います。

`fan` コマンドが使える iLO 4 が必要です（iLO 4 2.73 で確認）。

```bash
pip install requests pexpect
python3 ilo_fan.py run --ip 192.168.0.14 --user USER --password PASS --speed 64
python3 ilo_fan.py status --ip 192.168.0.14 --user USER --password PASS
```

`--speed` は 0〜255 のファン上限です。高負荷でもこの値を超えないので、温度に注意してください。
