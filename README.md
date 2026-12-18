# iDraw

## プロジェクト概要
iDrawは、ユーザーが作成したSVGファイルを使用してAxiDrawを制御するプロジェクトです。

## 必要なモジュール
- Raspberry Pi 4B
- Arduino Uno
- AxiDraw

## 環境
- Python 3.11

## セットアップ

**注意: 以下のセットアップを行う前に、仮想環境を作成することをお勧めします。**

```sh
$ python3 -m venv your_venv_name
$ source your_venv_name/bin/activate
```

### Raspberry Piでのセットアップ

1. リポジトリをクローンする:
    ```sh
    $ git clone https://github.com/junseiTanaka/idraw.git
    ```

2. Inkscapeアプリケーションをインストールする:
    ```sh
    $ sudo apt update
    $ sudo apt install snapd
    $ sudo reboot
    $ sudo snap install core
    $ sudo snap install inkscape
    ```
3. AxiDraw_API
   ```sh
   $ python -m pip install https://cdn.evilmadscientist.com/dl/ad/public/AxiDraw_API.zip
   ```
4. 必要なパッケージをインストールする:
    ```sh
    $ cd idraw
    $ pip install -r requirements.txt
    ```
5. USBポートの名前を固定
   ArduinoとRaspiを接続(ペンプロッターは接続しない)
   ```sh
   $ udevadm info -a -n ttyACM0
   ```
   ATTRS{idProduct}=="AAA"
   ATTRS{idVendor}=="BBB"
   の出力結果をメモする。
   ```sh
   $ sudo nano /etc/udev/rules.d/99-usb-serial.rules
   ```
   
   99-usb-serial.rules
   ```sh
   SUBSYSTEM=="ttyACM*", ATTRS{idProduct}=="AAA(先ほど調べた値)", ATTRS{idVendor}=="BBB(先ほど調べた値)", SYMLINK+="arduino",MODE="0666"
   ```
   ctl-Xで抜け出し、yを押して保存。
   udevの再起動をするために以下を実行
   ```sh
   $ sudo udevadm trigger
   ```
   最後に
   ```sh
   $  ls /dev/arduino
   ```
   でファイルが見つかれば完了。
   
# 使い方
## ①SVGデータをPATHデータに変換する
### SVGデータがある場合
1. AxiDrawで描いて欲しいSVGデータを用意する。
2. SVGデータを`idraw/src/svg`ディレクトリに移動する。
3. ターミナルから以下を実行し、新しいファイルが`path_svg`ディレクトリ内に保存されていることを確認する:
    ```sh
    $ python3 SVGConverter.py
    ```
    
5. AxiDrawとRaspberry PiをUSB接続する。
6. Arduino UnoとRaspberry PiをUSB接続する。

### SVGデータがないが、書きたい文字がjsonファイルにある場合
1. AxiDrawで描いて欲しい文字が書かれたjsonデータを用意する。
2. jsonデータを`idraw/src/json`ディレクトリに移動する。
3. ターミナルから以下を実行し、新しいファイルが`path_svg`ディレクトリ内に保存されていることを確認する:
    ```sh
    $ python3 ~/idraw/src/SVGConverter.py
    ```
    
5. AxiDrawとRaspberry PiをUSB接続する。
6. Arduino UnoとRaspberry PiをUSB接続する。

~~**注意: USB接続の順番を守ること。AxiDraw → Arduino Unoの順番でRaspberry Piに接続する。**~~
USB接続はどちらからでも大丈夫です。
## ②AxiDrawを実行する
7. ターミナルから以下を実行する:
    ```sh
    $ python3 ~/idraw/src/AxiDrawController.py
    ```
①は毎度実行する必要はありません。一度PATHデータが生成されれば②だけ実行すれば大丈夫です。

```
## License
This project is licensed under the MIT License. See the [LICENSE](LICENSE) file for details.
```

---

## Webコントロールパネル・紙送り（このリポジトリで追加）

**使い方・セットアップの手順書: [docs/MANUAL.md](docs/MANUAL.md)**

### 構成
| パス | 内容 |
|---|---|
| `webui/app.py` | ブラウザから操作するコントロールパネル（Flask、`http://idraw.local/`） |
| `webui/plot_job.py` | 描画ジョブ本体。ページごとに Arduino へ `roll` を送り、`complete` を待ってから描画 |
| `webui/image_to_svg.py` | 画像 → SVG 変換 |
| `webui/static/index.html` | UI |
| `webui/wifi.py`, `webui/static/wifi.html` | Wi-Fi 設定画面（`/wifi`） |
| `webui/static/guide.html` | 使い方ガイド（`/guide`、本体ラベルの印刷） |
| `webui/settings.json` | ペン高さ・速度・紙送りタイムアウトなどの既定値 |
| `webui/restart.sh` | UI の再起動 |
| `pi-setup/` | 自動起動（`install-autostart.sh`）、Wi-Fi 設定・設定用 Wi-Fi・ホスト名（`install-wifi-setup.sh`）、USB 名固定（`99-usb-serial.rules`） |
| `arduino/paper_roll/` | 紙送り用 Arduino Uno スケッチ |

### 紙送り（Arduino Uno + DRV8825）
- 配線: STEP = D9、DIR = D7、**EN = D4**（LOW で有効）、SLP・RST は 5V
- シリアル 115200bps。`roll <ステップ数>\n` を受けると、その分送って `complete` を返す（負の数で逆向き、数字なしの `roll` は 2000 ステップ）
- 送る量と向きは Web UI の「設定」（`roll_steps` / `roll_reverse`）で変える
- 送っている間だけドライバを有効にし、待機中は EN=HIGH で電流を切る（待機中にモーターが発熱しない）
- Pi 上では `/dev/arduino`（udev のシンボリックリンク）として参照

書き込み（Pi 上）:
```sh
arduino-cli compile --fqbn arduino:avr:uno arduino/paper_roll
arduino-cli upload  -p /dev/arduino --fqbn arduino:avr:uno arduino/paper_roll
```

### Web UI の起動
```sh
bash pi-setup/install-autostart.sh   # 自動起動に登録
bash webui/restart.sh                # 再起動
```
