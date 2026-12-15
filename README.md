# AddressX for QGIS

Search for a Bulgarian address as you type, select a suggestion and add it as a point in your QGIS project. Advanced tools geocode addresses from layers or tables, reverse geocode coordinates or point layers, and show API credit usage.

## Requirements

- QGIS 3.40 or later in the 3.x series. The interface is currently in Bulgarian.
- Internet access and a DataMap Europe AddressX account with rights for the methods you plan to use. Account permissions and credit limits can vary.
- The plugin uses the Python components built into QGIS and the QGIS network manager.

## Install and try

1. In QGIS, open **Plugins → Manage and Install Plugins → Install from ZIP**. Select the AddressX release ZIP and install it. Open **AddressX – адреси** from the plugins menu or toolbar.
2. Open **Връзка с AddressX**, select the API server given for your account, and enter your AddressX username and password. If you need a review or trial account, reach DataMap Europe at [office@datamap.bg](mailto:office@datamap.bg).
3. Type **София, жк Младост 1, бл. 79, вх. А** in the address box. Select a result and press **Добави точка в картата**.
4. Open **Разширени инструменти** for batch geocoding, reverse geocoding and credits. Load one of the files in [examples](examples/) through the QGIS delimited text importer with a semicolon separator. For address geocoding choose **No geometry** and select the `address` field. For reverse geocoding choose either the point geometry or the `lon` and `lat` fields in EPSG:4326.

Detailed Bulgarian instructions are in the [plugin guide](qgis_addressx/README.md).

## Data and access

The plugin sends the address searches, address records or coordinates involved in a lookup to the selected AddressX API server. Credentials are sent to the AddressX authentication endpoint over HTTPS. The password and access token stay in memory during the plugin session. QGIS settings remember the server and display mode.

See [LICENSE](LICENSE) and [NOTICE](NOTICE.md) for the plugin code and the boundary with the AddressX service. For technical feedback, use the repository issue tracker. Use a public or sample address in an issue and remove credentials and customer records from screenshots or logs.
