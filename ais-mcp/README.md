<p align="center">
  <a href="https://hackerdogs.ai">
    <img src="https://hackerdogs.ai/images/logo.png" alt="Hackerdogs" width="120"/>
    <br/>
    <img src="https://readme-typing-svg.demolab.com?font=Orbitron&weight=700&size=20&duration=1&pause=10000000&color=000000&center=true&vCenter=true&repeat=false&width=180&height=28&lines=hackerdogs" alt="hackerdogs"/>
  </a>
</p>

# AIS MCP Server

MCP server for live ship positions and identity data from [AISStream.io](https://aisstream.io), a free websocket feed of terrestrial AIS (Automatic Identification System) messages.

## What is AISStream?

Ships broadcast AIS messages with their position, speed, course and navigational status every few seconds while under way, and their identity (name, IMO, call sign, type, size, destination) every six minutes. AISStream relays messages received by a global network of shore stations over a websocket, filtered by bounding box, MMSI and message type. **API key required (free)**: sign in at [aisstream.io](https://aisstream.io) and set `AISSTREAM_API_KEY`.

AISStream has no "look up a ship" REST endpoint, so each tool opens a short subscription and listens for up to `listen_s` seconds (capped by `AIS_MAX_LISTEN_S`, default 90).

## Tools Reference

| Tool | Arguments | Returns |
|------|-----------|---------|
| `vessel_position` | `vessel` (MMSI, IMO or exact name), `listen_s` (default 45) | Latest position, speed, course, heading, navigational status, plus static data if heard |
| `vessel_static` | `vessel`, `listen_s` (default 60) | Name, IMO, call sign, ship type, length and beam, draught, destination, ETA |
| `area_snapshot` | `area` ('lat,lon' or 'west,south,east,north'), `radius_km` (default 25, max 200), `listen_s` (default 30), `max_vessels` | Vessels broadcasting in the area, with position, speed, status and type |

Every successful result also includes a `facts` block (`attributes` plus typed `links` such as `coordinates` and `vessel`) that SLOSINT ingests directly.

**Limits to keep in mind**

- An MMSI is filtered server-side and answers in seconds. An IMO or ship name only appears in static messages, so the server reads the global stream until it hears that ship (up to `listen_s` and `AIS_MAX_MESSAGES`).
- Coverage is terrestrial: ships far offshore may not be heard. "Not heard" is not evidence that a ship turned off its transponder.
- This is live data only. AISStream keeps no history.

## Example Prompts

- "Where is MMSI 538007130 right now, and what is its speed and destination?"
- "Which ships are anchored within 20 km of 25.9,56.6 (off Fujairah)?"
- "What IMO number and ship type does the vessel FRONT ALTAIR broadcast?"
- "List tankers currently in the box 56.0,25.5,57.0,26.5."

## Deploy

### Docker Compose (recommended)

```bash
AISSTREAM_API_KEY=your-key docker-compose up -d
```

### Docker Run (stdio mode)

```bash
docker run -i --rm -e AISSTREAM_API_KEY=your-key hackerdogs/ais-mcp:latest
```

### Docker Run (HTTP streamable mode)

```bash
docker run -d -p 8713:8713 \
  -e MCP_TRANSPORT=streamable-http \
  -e MCP_PORT=8713 \
  -e AISSTREAM_API_KEY=your-key \
  hackerdogs/ais-mcp:latest
```

## MCP Client Configuration

### Stdio mode (default)

```json
{
  "mcpServers": {
    "ais-mcp": {
      "command": "docker",
      "args": ["run", "-i", "--rm", "-e", "AISSTREAM_API_KEY", "hackerdogs/ais-mcp:latest"],
      "env": { "AISSTREAM_API_KEY": "your-key" }
    }
  }
}
```

### HTTP streamable mode

```json
{
  "mcpServers": {
    "ais-mcp": { "url": "http://localhost:8713/mcp" }
  }
}
```

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `AISSTREAM_API_KEY` | (required) | AISStream.io API key |
| `MCP_TRANSPORT` | `stdio` | `stdio` or `streamable-http` |
| `MCP_PORT` | `8713` | HTTP port |
| `AIS_MAX_LISTEN_S` | `90` | Upper bound on `listen_s` |
| `AIS_MAX_MESSAGES` | `200000` | Messages one call may read from the global stream |
| `AISSTREAM_URL` | `wss://stream.aisstream.io/v0/stream` | Stream endpoint (tests point it at a local server) |

## Testing

```bash
pip install -r requirements.txt pytest pytest-asyncio
pytest -q test_ais_mcp.py      # offline: a local websocket server plays AISStream
./test.sh                      # container compliance (build the image first)
```
