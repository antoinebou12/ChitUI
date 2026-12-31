# ChitUI

[![Tests](https://github.com/antoinebou12/ChitUI/actions/workflows/tests.yml/badge.svg?branch=master)](https://github.com/antoinebou12/ChitUI/actions/workflows/tests.yml)

A modern web UI for managing Chitubox SDCP 3.0-compatible resin 3D printers.

## ✨ Features

- **🧊 Studio** - Go from an idea to a sliced file in the browser: import a model, search model sites, or let AI make one from a picture or a description
- **🎨 Your choice of 3D generator** - Free on your own computer, or [Meshy, Tripo or Hunyuan3D](#-studio) with your own API key. If the online one fails, your computer steps in
- **🔪 Built-in slicer** - Supports, copies, print time and resin use, with a picture of every layer before you print
- **🤖 Works with AI assistants** - Give Claude or another assistant ChitUI's address and it can go [from an idea to a print](#-ai-assistants-mcp)
- **🔍 Smart Discovery** - Find SDCP-compatible printers on your local network once. ChitUI remembers them and connects whenever they are on
- **📊 Real-time Monitoring** - Track print progress, status, and parameters with live updates
- **📁 File Management** - Files on the printer and its USB drive, with folders, downloads, previews, print time and resin
- **🩺 Condition and history** - Release film wear, screen hours, free storage, and past prints with the reason they failed
- **📷 Camera Integration** - Live stream from printers with built-in cameras (like Elegoo Saturn 4 Ultra)
- **🖱️ Remote Control** - Start, pause, resume and stop prints, or skip warming up, from anywhere on your network
- **🔔 Messages about prints** - On your phone through [ntfy](https://ntfy.sh), or in Discord, Slack or Home Assistant, when a print finishes, fails or pauses
- **👥 Multi-user Support** - Role-based authentication with admin and user privileges
- **🌓 Dark/Light Themes** - Modern, responsive UI with automatic and manual theme switching
- **📱 Mobile Friendly** - Control your printers from any device with a web browser
- **📦 Docker Ready** - Easy deployment using Docker with host network support


## 🖼️ Screenshots

![Following a print](docs/images/printers.png)
![Preparing a model that AI made from a picture](docs/images/studio-prepare.png)
![Slicing a model, with the picture of each layer](docs/images/studio-slicing.png)
![Choosing who makes the 3D model](docs/images/studio-makers.png)
<img src="docs/images/phone.png" alt="Studio on a phone" width="300">

## 🚀 Installation

### Prerequisites

- Python 3.10 or newer
- Network access to your SDCP-compatible 3D printers
- For the camera: a printer with a camera, and [ffmpeg](https://ffmpeg.org/download.html) on the computer that runs ChitUI
- For AI-made models: an NVIDIA graphics card, or an API key from an online service (see [Studio](#-studio))
- For AI assistants: [uv](https://docs.astral.sh/uv/getting-started/installation/) (already in the Docker image)

### Method 1: Standard Installation

1. **Clone the repository**:
   ```bash
   git clone https://github.com/antoinebou12/ChitUI.git
   cd ChitUI
   ```

2. **Create and activate a virtual environment**:
   ```bash
   python -m venv .venv
   
   # On Windows:
   .venv\Scripts\activate
   
   # On Linux/Mac:
   source .venv/bin/activate
   ```

3. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

4. **Launch the application**:
   ```bash
   python main.py
   ```

   The database is created at the first start. To use your own settings, copy `config/default.yaml` to
   `config/config.yaml`, edit it and start with `python main.py --config config/config.yaml`.

   By default, ChitUI will be available at `http://localhost:54780` with the default login credentials (admin/admin).

### Method 2: Docker Installation

#### Using Docker Run:

```bash
docker build -t chitui:latest .
docker run --rm --name chitui --net=host \
  -v ./instance:/app/instance \
  -v ./data:/app/data \
  -v ./backups:/app/backups \
  -v ./config:/app/config \
  -v ./uploads:/app/uploads \
  -v ./logs:/app/logs \
  -e ADMIN_PASSWORD=yourpassword \
  chitui:latest
```

#### Using Docker Compose:

1. **Create docker-compose.yml**:
   ```yaml
   version: '3.8'
   
   services:
     chitui:
       build: .
       image: chitui:latest
       container_name: chitui
       network_mode: host
       volumes:
         - ./instance:/app/instance  # accounts and settings
         - ./data:/app/data          # printers, models, previews, API keys and access keys
         - ./backups:/app/backups    # a copy of the accounts and settings, made every day
         - ./config:/app/config
         - ./uploads:/app/uploads
         - ./logs:/app/logs
       environment:
         - PORT=54780
         - HOST=0.0.0.0
         - DEBUG=false
         - LOG_LEVEL=INFO
         - ADMIN_USER=admin
         - ADMIN_PASSWORD=yourpassword
       restart: unless-stopped
   ```

2. **Launch with docker-compose**:
   ```bash
   docker-compose up -d
   ```

#### Updating:

```bash
git pull
docker-compose up -d --build
```

Accounts, settings, printers and models stay in the folders next to `docker-compose.yml`. `ADMIN_PASSWORD` only counts the first time,
when the account is made. Later, change the password under **Your account**.

**Does your container not have the `instance` folder yet?** Then the accounts are still inside it, and an update would
delete them. Copy them out first, while it runs:

```bash
docker cp chitui:/app/instance .
```

This replaces `./instance/chitui.db`. If you have that file already, it holds the accounts of a ChitUI you started without
Docker in the same folder, so copy only if you prefer those of the container. From then on both use the same accounts. Do not
run both at the same time.

> **⚠️ Important Note:** ChitUI requires host networking for printer discovery to work properly. This is because it needs to broadcast UDP packets on your local network to find printers.

## 📋 Usage

### Command Line Options

```
ChitUI - Web UI for Chitubox SDCP 3.0 resin printers

Options:
  -c, --config PATH      Path to configuration file
  -h, --host TEXT        Host to bind the server to
  -p, --port INTEGER     Port to bind the server to
  -d, --debug            Enable debug mode
  --no-auto-backup       Do not back up the database every day
  -l, --log-level TEXT   Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL)
  --db, --database TEXT  Database URI (e.g., sqlite:///chitui.db)
  --help                 Show this message and exit.

Commands:
  run        Run the ChitUI web server (default)
  db         Back up, restore and upgrade the database (see: python main.py db --help)
```

### Database Management

#### Database Configuration

ChitUI supports multiple database backends:

1. **SQLite** (default):
   ```yaml
   database_uri: "sqlite:///chitui.db"
   ```

2. **MySQL**:
   ```yaml
   database_uri: "mysql+pymysql://username:password@localhost/chitui"
   ```

3. **PostgreSQL**:
   ```yaml
   database_uri: "postgresql+psycopg2://username:password@localhost/chitui"
   ```

#### Database Backup

Create a database backup:
```bash
python main.py db backup --desc "before the update"
```

List the backups, and restore one by its ID:
```bash
python main.py db backups
python main.py db restore <ID>
```

Restart ChitUI after restoring. With Docker, put `docker exec -it chitui` in front of these commands.

## 🧊 Studio

Open **Studio** and follow the four steps: Model, Prepare, Slice, Print.

**Get a model**

| From | What you need |
|------|---------------|
| A file | STL, OBJ, 3MF, GLB, PLY or ZIP |
| A picture, as a relief or lithophane | Nothing |
| A picture, as a full 3D object | The free generator below, or an API key |
| A description in words | An API key |
| Smithsonian 3D | Nothing |
| Sketchfab | Searching is free, importing needs your API token |
| Thingiverse | Your API token |
| MyMiniFactory, Cults3D | Your API key. Search only, downloads happen on their site |
| Printables, MakerWorld, Thangs, Nexprint, Creality Cloud | ChitUI opens their search page. They have no public API |

**Online 3D generators**

| Service | Credits per model (draft / standard / fine) | Get a key |
|---------|---------------------------------------------|-----------|
| Meshy | 5 / 20 / 25 | [meshy.ai](https://www.meshy.ai/developers/keys), needs a paid plan |
| Tripo | 30 / 30 / 45 | [tripo3d.ai](https://developers.tripo3d.ai/en/keys) |
| Hunyuan3D | 15 / 15 / 15 | [Tencent Cloud](https://console.tencentcloud.com/cam/capi), a SecretId and a SecretKey |

In Studio, choose the service under **Made by** and add your key. It is stored on the computer that runs ChitUI and never
shown again. ChitUI tells you what is sent and how many credits it takes before you start. Credits are what the services
listed in December 2026. When a service is unreachable or out of credits, your own computer makes the model instead, if the
generator below is installed.

**Install the 3D generator** (optional, a download of several GB, needs an NVIDIA card):

```bash
python scripts/setup_generator.py
```

It runs [Hunyuan3D-2mini](https://huggingface.co/tencent/Hunyuan3D-2mini) on your computer; pictures are not sent
anywhere. It gets its own environment in `.venv-gen` and puts its weights in `models/`. Delete both to uninstall.
Tencent's licence does not cover use in the European Union, the United Kingdom or South Korea.

**Slice** writes `.goo` files for Elegoo Saturn, Mars and Jupiter printers. Take the exposure times from your resin's data
sheet, and look through the layers before you print.

It also works without the web page. `--help` lists the printers and the other settings:
```bash
python app/slicer/goo_format.py model.stl -o model.goo --printer saturn4ultra
```

## 🤖 AI assistants (MCP)

ChitUI is also an [MCP](https://modelcontextprotocol.io) server. An assistant can find or make models, prepare and slice them,
look at layers and the camera, send files and follow prints. It asks you before it starts or stops a print, deletes a file or
spends credits.

1. In ChitUI, open **Your account** and choose **Create access key**.
2. Connect your assistant:
   - **Claude Code**: run the command that ChitUI shows. It looks like this:
     ```bash
     claude mcp add --transport http --scope user chitui http://localhost:54780/mcp --header "Authorization: Bearer <key>"
     ```
   - **Claude Desktop**: download the extension from the same page, open it and paste the key.
   - **Other apps**: use the address `http://<ChitUI>:54780/mcp` and the key as a bearer token.
3. Try *"Print a small dragon for my desk"* or *"How are my printers doing?"*

The computer that runs ChitUI needs [uv](https://docs.astral.sh/uv/getting-started/installation/), which fetches
[FastMCP 4](https://gofastmcp.com) the first time. Apps that can only start a program can run `chitui_mcp.py` themselves.

The key acts for your user, but only for printers and Studio. You can replace or remove it on the same page.
ChitUI uses plain HTTP, so only use the key on a network you trust.

## 🔌 Web API

Everything the pages do is also a web API, described at `/api/swagger.json`. Send an access key as
`Authorization: Bearer <key>`.

## ⚙️ Configuration

### Configuration File

ChitUI can be configured using a YAML configuration file at `config/config.yaml`:

```yaml
# Network settings
host: "0.0.0.0"
port: 54780

# Application settings
debug: false
log_level: "INFO"
upload_folder: "uploads"
log_folder: "logs"

# Database settings
database_uri: "sqlite:///chitui.db"

# User settings
admin_user: "admin"
admin_password: "admin"
```

### Environment Variables

You can also configure ChitUI using environment variables:

| Variable | Description | Default |
|----------|-------------|---------|
| `HOST` | Host address to bind to | "0.0.0.0" |
| `PORT` | Port to listen on | 54780 |
| `DEBUG` | Enable debug mode | false |
| `LOG_LEVEL` | Logging level | "INFO" |
| `UPLOAD_FOLDER` | Directory for temporary file uploads | "uploads" |
| `LOG_FOLDER` | Directory for log files | "logs" |
| `ADMIN_USER` | Default admin username | "admin" |
| `ADMIN_PASSWORD` | Default admin password | "admin" |
| `DATABASE_URI` | Database connection URI | "sqlite:///chitui.db" |

## 🖨️ Supported Printers

ChitUI speaks version 3 of ChiTu's SDCP protocol. ChitUI is tested against a pretend printer; the list below comes from the
protocol's documentation and from projects that use these printers.

| Printer | Works with ChitUI | Files it reads |
|---------|-------------------|----------------|
| Elegoo Saturn 4, Saturn 4 Ultra, Saturn 4 Ultra 16K | Yes | `.goo` |
| Elegoo Mars 5, Mars 5 Ultra | Yes | `.goo` |
| UniFormation GK3, GK3 Pro | Should work, port 3031 is found by itself | `.ctb`, slice in another program |
| UniFormation GKtwo | With the community's firmware bridge | `.ctb`, slice in another program |
| Others with a ChiTu board and SDCP 3 | Should work | Depends on the printer |
| Elegoo Saturn 2, Saturn 3, Saturn 3 Ultra, Mars 3, Mars 4 Ultra, Jupiter, Jupiter SE | No, they use an older SDCP over MQTT | |
| Elegoo Jupiter 2 | No, it has its own protocol | |

ChitUI's slicer writes `.goo`. You can still use it for a printer that ChitUI cannot reach: download the file and carry it
over on a USB drive.

> **📷 Camera**: works on models with a built-in camera, such as the Saturn 4 Ultra and Mars 5 Ultra.

> **🔓 Security**: SDCP has no password. Anyone on your network can control these printers, with or without ChitUI.

## 🔍 Troubleshooting

### Common Issues

1. **Cannot discover printers**:
   - Make sure your printers are on the same network as ChitUI
   - Check if UDP port 3000 is not blocked by your firewall
   - Try adding printers manually using their IP addresses

2. **A printer stays offline although it is on**:
   - Its address has probably changed. Press **Find printers**, or add it by its new address
   - To prevent that, let your router always give the printer the same address
   - ChitUI keeps your printers in `data/printers.json`. The daily backup does not include this file

3. **Camera streaming not working**:
   - Verify that your printer model has a built-in camera
   - Install ffmpeg on the computer that runs ChitUI
   - Close other apps that show the camera: most printers allow one viewer. ChitUI shares its stream between browsers
   - Ensure the printer firmware is up to date
   - Check if the camera is enabled in the printer settings

4. **File uploads failing**:
   - Check the ChitUI logs for detailed error information
   - Ensure the file type is supported (.ctb, .goo, .prz)
   - Verify that the uploads directory is writable

### Getting Help

- Check the logs in the `logs` directory for more detailed error information
- File an issue on the GitHub repository if you encounter a bug

## 🤝 Contributing

Contributions are welcome! Here's how you can help:

1. **Fork the repository**
2. **Create a feature branch**: `git checkout -b feature/amazing-feature`
3. **Commit your changes**: `git commit -m 'Add some amazing feature'`
4. **Push to the branch**: `git push origin feature/amazing-feature`
5. **Open a Pull Request**

### Development Setup

1. Clone the repository and set up a virtual environment as described in the installation section
2. Install development dependencies:
   ```bash
   pip install -r requirements-dev.txt
   playwright install chromium
   ```
3. Run tests:
   ```bash
   pytest -n 3                                          # three tests at a time
   pytest --headed --slowmo 300 tests/test_studio.py    # watch it work
   pytest --tracing retain-on-failure                   # record what happened when a test fails
   ```
   The tests drive a real ChitUI in a browser against a pretend printer and pretend online services on your own computer.
   They never contact a real printer or spend credits. Screenshots are saved to `test-results/`. The assistant tests need
   uv, or `CHITUI_MCP_PYTHON` set to a Python 3.11 or newer that has FastMCP.

   GitHub also runs them on every push and pull request, on Linux and Windows. When one fails, its page there offers
   screenshots and a recording to download; `playwright show-trace trace.zip` plays the recording.

## 🙏 Thanks

ChitUI started as [jangrewe/ChitUI](https://github.com/jangrewe/ChitUI). How real printers behave was learned from
[ChiTu's protocol documentation](https://github.com/cbd-tech/SDCP-Smart-Device-Control-Protocol-V3.0.0),
[sdcp-saturn-4-ultra](https://github.com/alfiedennen/sdcp-saturn-4-ultra), [cthulhu](https://github.com/nakomis/cthulhu),
[elegoo-homeassistant](https://github.com/danielcherubini/elegoo-homeassistant) and [UVtools](https://github.com/sn4k3/UVtools).

## 📜 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## 📧 Contact

- GitHub Issues: [https://github.com/antoinebou12/ChitUI/issues](https://github.com/antoinebou12/ChitUI/issues)

---

<p align="center">
Made with ❤️ for the 3D printing community
</p>
