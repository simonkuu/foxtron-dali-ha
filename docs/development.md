# Development

## Tests

Home Assistant needs Python 3.14. With [uv](https://docs.astral.sh/uv/):

```sh
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python -r requirements_test.txt -e ../foxtron-dali-lib
.venv/bin/pytest
```

The tests run the whole integration against `foxdali.fake.FakeBus`, a fake converter port on
127.0.0.1, so they need no hardware.

## A development Home Assistant on real buses

`.dev/` is gitignored. A Home Assistant there loads this checkout through a symlink:

```sh
uv venv --python 3.14 .dev/venv
uv pip install --python .dev/venv/bin/python homeassistant -e ../foxtron-dali-lib
mkdir -p .dev/config/custom_components
ln -s ../../../custom_components/foxtron_dali .dev/config/custom_components/foxtron_dali
.dev/venv/bin/hass -c .dev/config
```

Bind it to this computer only. Since Home Assistant 2026.11 the HTTP settings live in
`.storage`: a changed setting runs as a trial and is reverted (with a restart) unless it is
confirmed within 5 minutes. Over the WebSocket API: `{"type": "http/config/configure", "config":
{"server_host": ["127.0.0.1"], "server_port": 8124}}`, which restarts Home Assistant, then
`{"type": "http/config/promote"}`. Without the Supervisor nothing restarts Home Assistant when it
exits with code 100, so run it in a loop:

```sh
while .dev/venv/bin/hass -c .dev/config; [ $? -eq 100 ]; do :; done
```

**Never connect a second Home Assistant straight to a converter that is in use.** A converter
port serves one client: the new connection displaces the old one (your production Home
Assistant, FOXsoft). Connect through the foxdali gateway add-on instead, which shares each port.

Setting up the entry runs a bus scan. The control-device part (24-bit queries) has made some
dimmers switch on by themselves (design decision D19); to skip it, copy the production
instance's scan store (`.storage/foxtron_dali.<entry id>.scan`) under the new entry's ID before
the first start, or untick "Scan control devices".
