# Pi with Neon on a connected VPS

Run this optional installer on the Linux machine that runs the connected Omnigent host. It installs the pinned Pi CLI under the VPS user's home, configures Pi's own provider mode in Omnigent, and makes `Pi` available on the host's existing `PATH`. The setup works with a normal connected-host workspace. It is separate from the managed **Send off** workers.

## Install

1. Use the same user and Python environment as `omnigent-host.service`. Install the Node version required by the [Pi lock](package-lock.json) and a working Bubblewrap package. On Ubuntu 24.04, enable the distribution's Bubblewrap AppArmor profile if unprivileged namespace setup is denied. [Ubuntu sandbox setup](https://learn.chatgpt.com/docs/sandboxing?surface=cli)
2. In a private directory, put the HTTPS Neon branch gateway origin in `gateway.url` and the branch-scoped `ai_gateway:invoke` token in `gateway.token`. Both files must be owned by the VPS user with mode `0600`. Point the installer at this directory. [Neon gateway authentication](https://neon.com/docs/ai-gateway/authentication)
3. Copy [the example config](config.example.json) and set the Node prefix, the credential directory, and the connected host's actual `OMNIGENT_CONFIG_HOME` and `OMNIGENT_DATA_DIR`. Use `/usr` as the Node prefix for `/usr/bin/node`. Ensure the connected host has `~/.local/bin` on its `PATH`.

```sh
/path/to/omnigent-host/.venv/bin/python deploy/omnigent/pi_neon.py install \
  --config "$HOME/.config/factory/pi-neon-install.json"
```

If `~/.local/bin/pi` already points to a different installation, keep a copy of that launcher and move it aside before running the installer. Run the same installer again to apply updates from a reviewed Factory release. The installed files live in `~/.local/share/factory/pi-neon`, outside the release checkout, so they survive a release rotation. Use `--no-refresh-timer` for a staged installation where the production user timer would be out of scope.

## Use and verify

Start a new Omnigent chat on the connected VPS and select **Pi**, then select a **Neon** model. The host refreshes harness readiness automatically. The model catalog combines the branch's enabled entries with Neon's public capabilities and rates. It includes text-capable chat models and excludes the dedicated embeddings and decision endpoints. Existing chats use the model list captured at launch. A new chat receives the current list. [Neon model reference](https://neon.com/docs/ai-gateway/models)

The user timer refreshes model metadata every six hours. To refresh sooner, run `systemctl --user start omnigent-pi-neon-catalog.service`. The refresh reads model metadata. Chat turns consume Neon credits.

Pi can write to the selected workspace and its per-session runtime state. Its launcher masks the VPS user's other home paths and mounts the Neon credential read-only for the provider. Verify the setup in a disposable repo by selecting a Neon model, editing a file, and running its tests. Use a sibling fixture to verify the write boundary.

To switch models in an existing Pi chat, open the model picker beside the message box and choose another model. The picker keeps showing the last confirmed model while Pi applies the switch. If the switch fails, the chat shows an error and the picker keeps showing the model Pi is running.
