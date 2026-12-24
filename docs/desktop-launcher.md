# Desktop launcher

A launcher lets you start qPlot from an icon, without opening a terminal. It is
available on Windows and macOS, and does not need administrator rights.

## Create the launcher

1. Start qPlot and choose **Settings → Desktop integration**.
2. Choose where to put the launcher, whether you want a desktop shortcut, and
   whether to register file associations.
3. Select **Install launcher**.

You can also do this from a terminal, with qPlot's environment activated:

```console
python -m qplot.desktop setup --file-associations
```

On Windows this adds **qPlot** to the Start menu. On macOS it creates
`qPlot.app` in the `Applications` folder inside your home folder. Both also get
a desktop shortcut.

### File associations

File associations add qPlot to the **Open with** menu for `.db` files. They
also give QCoDeS databases, and the `-wal` and `-shm` files that sit beside
them, their own icons. Your default program for `.db` files does not change.

This is optional because other programs also use `.db` files, and theirs may
get the same icons.

## Open a database from its folder

This needs file associations.

- **Windows:** right-click the file and choose **Open with → Choose another
  app → qPlot QCoDeS viewer**. The wording depends on your version of Windows.
- **macOS:** right-click the file and choose **Open With → Other**, then select
  `qPlot.app`.

## Keep the launcher working

The launcher uses the Python environment that created it.

- **Upgrading qPlot** in the same environment normally needs no change.
- **If you move or replace the environment,** the launcher stops working.
  Create a new environment, then remove the launcher and install it again.
- **On macOS,** the app may need permission to read the folder that contains the
  environment. See
  [qPlot.app does not start on macOS](troubleshooting.md#qplotapp-does-not-start-on-macos).

## Remove the launcher

Choose **Settings → Desktop integration** and select **Remove integration**, or
run:

```console
python -m qplot.desktop remove
```

This also removes the desktop shortcut that qPlot created and the file
associations. It does not remove qPlot, your settings or any databases. Unpin
any Dock or taskbar icons yourself.

## Command options

| Option | Effect |
| --- | --- |
| `--file-associations` | Adds **Open with** and the file icons. |
| `--no-desktop-shortcut` | Does not create a desktop shortcut. |
| `--destination PATH` | Uses another location: a `.app` path on macOS or a folder on Windows. Give the same path when removing the launcher. |

The command never overwrites an existing launcher or shortcut. To update one,
select **Update launcher** in the **Desktop integration** dialog, or remove it
and run setup again.
