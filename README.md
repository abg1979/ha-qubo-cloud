# Qubo Cloud for Home Assistant

A custom integration for Home Assistant that controls and monitors Hero Electronix Qubo smart plugs and HPH-series air purifiers through Qubo's cloud API.

Qubo Cloud is an independently maintained integration based on [Anonymous-AAA/ha-qubo](https://github.com/Anonymous-AAA/ha-qubo), originally created by Alen Antony, with changes from [himgang/ha-qubo](https://github.com/himgang/ha-qubo). It retains the original MIT license and copyright notice in [LICENSE](LICENSE). Existing integrations remain separate projects.

This integration connects to Qubo's cloud services and uses a persistent MQTT connection for device control and telemetry. An internet connection and Qubo's cloud services are required; devices may become unavailable and commands or readings may stop updating during a Qubo outage or connection problem.

## ✨ Features
* **UI Setup:** Fully configure the integration via the Home Assistant UI (Config Flow). No `configuration.yaml` editing required!
* **Instant Control:** Toggle your smart plug on and off instantly.
* **Energy Monitoring:** Live tracking of Power, Current, Voltage, and total energy consumption.
* **Session management:** Email and phone sessions can refresh in the background; rejected or older phone sessions require another SMS code.
* **Auto-Discovery:** Automatically discovers supported plugs and purifiers and uses their Qubo names in Home Assistant.
* **Air purifier control:** Exposes HPH-series purifiers as Home Assistant fans with power, three speeds, and Auto, Manual, Sleep, and QSensAI presets.
* **Air quality and filter sensors:** Reports PM2.5 concentration and remaining filter life for supported purifiers.

## 🔌 Supported Devices
* Qubo smart plugs/sockets. The maintainer has tested all socket types; the integration discovers Qubo plug devices from the account rather than requiring a specific socket model.
* Qubo Smart Air Purifiers (HPH series, including Q1000)

Purifier telemetry has been checked with a Q1000. Other HPH models may behave differently and have not all been verified.

## 📦 Installation

### Method 1: HACS (Recommended)
This is the easiest way to install and keep the integration updated.

1. Open Home Assistant and navigate to **HACS**.
2. Go to **Integrations**, click the three dots in the top right corner, and select **Custom repositories**.
3. Paste the URL of this repository: [https://github.com/abg1979/ha-qubo-cloud](https://github.com/abg1979/ha-qubo-cloud)
4. Select **Integration** as the category and click **Add**.
5. Click on the newly added **Qubo Cloud** integration and click **Download**. To try a release candidate, enable pre-releases in HACS and select the tagged version rather than `main`.
6. Restart Home Assistant.

**Fresh install only:** Qubo Cloud uses the `qubo_cloud` domain. It does not import settings, devices, entity IDs, dashboards, or automations from `qubo` or `qubo_community`. Disable the old integration before connecting the same devices to Qubo Cloud. Sign in again, then update any dashboards and automations that should use the new entities.

### Method 2: Manual Installation
1. Download the latest release from this repository.
2. Extract the zip file.
3. Copy the entire `custom_components/qubo_cloud` directory into your Home Assistant's `config/custom_components/` directory.
4. Restart Home Assistant.

## ⚙️ Configuration

1. In the Home Assistant UI, go to **Settings** -> **Devices & Services**.
2. Click the **+ Add Integration** button in the bottom right corner.
3. Search for **Qubo Cloud**.
4. Choose **password** or **phone**. For password, enter your Qubo account email and password. For phone, enter the digits and country calling code (for example `+91`), then enter the SMS code in Home Assistant. If several accounts match, select the account that owns your devices.
5. The integration discovers supported HSP plugs and HPH purifiers on the selected account and creates their entities.

**Phone sessions:** Phone sign-in uses unofficial Qubo endpoints and is experimental. The integration stores session access and refresh tokens in the Home Assistant config entry. Existing phone entries created before session refresh was added may need SMS reauthentication. If Qubo rejects refresh credentials, sign in again with a new SMS code. Protect your Home Assistant configuration and backups; never share passwords, one-time codes, or session tokens.

## 📊 Entities Created
Once configured, the integration creates a Home Assistant device for each supported plug or purifier.

### Smart plug entities

| Entity Type | Description | Unit |
| :--- | :--- | :--- |
| `switch` | Toggles the plug On/Off | - |
| `sensor` | Current Power Draw | `W` |
| `sensor` | Electrical Current | `mA` |
| `sensor` | Electrical Voltage | `V` |
| `sensor` | Energy Consumption Today | `kWh` |
| `sensor` | Time On Today | `m` |

### Air purifier entities

| Entity type | Description | Unit or options |
| :--- | :--- | :--- |
| `fan` | Power, fan speed, and operating preset | 3 speeds; Auto, Manual, Sleep, QSensAI |
| `sensor` | PM2.5 concentration | `µg/m³` |
| `sensor` | Remaining filter life | `h` |

The purifier fan's percentage control maps to three device speed levels. Qubo's purifier API is reverse-engineered; telemetry was checked against a live Q1000 account, but purifier control commands have not been verified on a live device. Behavior may vary across HPH models or firmware. PM2.5 and filter status are requested over MQTT every 60 seconds. Qubo reports PM2.5 concentration, not a composite or outdoor AQI.

*Plug meter refreshes are requested every 60 seconds; actual updates depend on Qubo's MQTT telemetry.*

## Troubleshooting and support

- If sign-in fails, check the account credentials, internet connection, and whether Qubo's service is available. For phone sign-in, request a fresh SMS code if the code is rejected or has expired.
- If devices are missing, confirm they appear in the Qubo app under the same account selected during setup, then reload the integration or restart Home Assistant.
- If entities are unavailable or readings stop changing, check Home Assistant's integration logs and the cloud connection. Plug meter readings and purifier status depend on Qubo MQTT telemetry.
- If a phone session is rejected or expires, use the reauthentication prompt and sign in again by phone.
- For help, open an [issue](https://github.com/abg1979/ha-qubo-cloud/issues) and include your Home Assistant version, integration version, device model, and relevant error message. Remove account details, passwords, OTPs, access tokens, and refresh tokens from logs or screenshots before sharing them.

## Using the purifier-card dashboard card

The integration creates standard Home Assistant entities. To use the optional third-party [`purifier-card`](https://github.com/denysdovhan/purifier-card):

1. In HACS, open **Frontend**, search for **Purifier Card**, and install it. If prompted, reload the browser or dashboard resources.
2. In Home Assistant, open a dashboard, choose **Edit dashboard** -> **Add card** -> **Manual**, and paste the YAML below.
3. Replace the example entity IDs with the actual IDs shown under **Settings** -> **Devices & Services** -> **Entities**. The IDs are based on your purifier's Qubo name and may differ from these examples.

```yaml
type: custom:purifier-card
entity: fan.q1000
aqi:
  entity_id: sensor.q1000_pm2_5
  unit: "µg/m³"
stats:
  - entity_id: sensor.q1000_pm2_5
    unit: "µg/m³"
    subtitle: PM2.5
  - entity_id: sensor.q1000_filter_life
    unit: h
    subtitle: Filter life
shortcuts:
  - name: Auto
    icon: mdi:brightness-auto
    preset_mode: Auto
  - name: Manual
    icon: mdi:fan
    preset_mode: Manual
  - name: Sleep
    icon: mdi:weather-night
    preset_mode: Sleep
  - name: QSensAI
    icon: mdi:creation
    preset_mode: QSensAI
  - name: Speed 1
    percentage: 33
  - name: Speed 2
    percentage: 67
  - name: Speed 3
    percentage: 100
```

The card's air-quality display uses the PM2.5 sensor, so its value is a particle concentration in `µg/m³`, not an AQI score. The `stats` section displays PM2.5 and filter life from their separate sensor entities. The card is maintained separately from this integration; see its [documentation](https://github.com/denysdovhan/purifier-card) for additional options.

## 🧪 Live testing without Home Assistant

To test plugs and purifiers directly against Qubo's cloud API and MQTT broker using the real integration code (only `requirements-test.txt` dependencies required):

```bash
# Read-only telemetry monitor + wildcard MQTT sniffer while using the Qubo app
python scripts/live_test.py --listen --sniff

# Interactive control REPL (supports password or phone OTP auth)
python scripts/live_test.py --auth phone --sniff
```

Use `--dump-sync` to inspect `/units/sync` device and shadow payloads, `--sniff-unit` to broaden MQTT sniffing to `/monitor/<unit>/#` and `/control/<unit>/#`, and `--session-file <path-outside-repo>` to reuse a phone session across runs.

## ⚠️ Disclaimer
This is a custom, unofficial integration. It is not affiliated with, endorsed by, or supported by Hero Electronix or Qubo. It relies on a reverse-engineered cloud API. Because of this, Qubo could change their API structure at any time, which may cause this integration to temporarily or permanently stop working. Use at your own risk!
