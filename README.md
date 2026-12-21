# Electrum-LCC — Lightweight Litecoin Cash wallet

**[Download Electrum-LCC for Windows x64](https://github.com/internauta1/litecoincash-electrum-wallet/releases/latest/download/Electrum-LCC-Windows-x64.exe)**

Run `Electrum-LCC-Windows-x64.exe` and follow the setup wizard. No installer or
separate header download is needed. The first sync downloads a verified header
archive of about 336 MB, then catches up with the Litecoin Cash network.

The Windows app keeps the same profile directory as Beta 4, `%APPDATA%\Electrum-LCC-Preview`.
Use **Help → Updates and release notes on GitHub** for manual updates.
Visit the [releases page](https://github.com/internauta1/litecoincash-electrum-wallet/releases)
for file checksums and version details.

```
Licence: MIT Licence
Author: Thomas Voegtlin
Port Maintainer: Hector Chu
Language: Python (>= 3.10)
Project: https://github.com/internauta1/litecoincash-electrum-wallet
```


## Building from source

Electrum-LCC is based on Electrum and Electrum-LTC. Most of the code is Python,
but not everything. The following sections describe how to run from source, but here
is a TL;DR:

```
$ sudo apt-get install libsecp256k1-dev
$ ELECTRUM_ECC_DONT_COMPILE=1 python3 -m pip install --user ".[gui,crypto]"
```

### Not pure-python dependencies

#### Qt GUI

If you want to use the Qt interface, install the Qt dependencies:
```
$ sudo apt-get install python3-pyqt6
```

#### QR code scanning

QR code recognition uses QtMultimedia and [zxing-cpp](https://github.com/zxing-cpp/zxing-cpp/):
```
$ sudo apt-get install python3-pyqt6.qtmultimedia libzxing3 (or libzxing4)
```

#### libsecp256k1

For elliptic curve operations,
[libsecp256k1](https://github.com/bitcoin-core/secp256k1)
is a required dependency.

If you "pip install" Electrum-LCC, by default libsecp will get compiled locally,
as part of the `electrum-ecc` dependency. This can be opted-out of,
by setting the `ELECTRUM_ECC_DONT_COMPILE=1` environment variable.
For the compilation to work, besides a C compiler, you need at least:
```
$ sudo apt-get install automake libtool
```
If you opt out of the compilation, you need to provide libsecp in another way, e.g.:
```
$ sudo apt-get install libsecp256k1-dev
```

#### libmwebd

Install the MWEB support module with:
```
$ ./contrib/make_mwebd.sh
```

#### cryptography

Due to the need for fast symmetric ciphers,
[cryptography](https://github.com/pyca/cryptography) is required.
Install from your package manager (or from pip):
```
$ sudo apt-get install python3-cryptography
```

#### hardware-wallet support

If you would like hardware wallet support,
[see this](https://github.com/spesmilo/electrum-docs/blob/master/hardware-linux.rst).


### Running from tar.gz

If you downloaded the official package (tar.gz), you can run
Electrum-LCC from its root directory without installing it on your
system; all the pure python dependencies are included in the 'packages'
directory. To run Electrum-LCC from its root directory, just do:
```
$ ./run_electrum
```

You can also install Electrum-LCC on your system, by running this command:
```
$ sudo apt-get install python3-setuptools python3-pip
$ python3 -m pip install --user .
```

This will download and install the Python dependencies used by
Electrum-LCC instead of using the 'packages' directory.
It will also place an executable named `electrum` in `~/.local/bin`,
so make sure that is on your `PATH` variable.


### Development version (git clone)

_(For OS-specific instructions, see [here for Windows](contrib/build-wine/README_windows.md),
and [for macOS](contrib/osx/README_macos.md))_

Check out the code from GitHub:
```
$ git clone --branch v4.8.3 https://github.com/internauta1/litecoincash-electrum-wallet.git
$ cd litecoincash-electrum-wallet
$ git submodule update --init
```

Run install (this should install dependencies):
```
$ python3 -m pip install --user -e .
```

Create translations (optional):
```
$ sudo apt-get install gettext
$ ./contrib/locale/build_locale.sh electrum/locale/locale electrum/locale/locale
```

Finally, to start Electrum-LCC:
```
$ ./run_electrum
```

### Run tests

The release matrix runs every module in `tests_lcc` and the shared Electrum
modules listed in `LCC_TEST_PATHS` in [.github/workflows/tests.yml](.github/workflows/tests.yml).
It uses the native MinotaurX verifier built from the same Core revision as Windows.
To run the wallet tests locally after building the library, use
`python -m pytest tests_lcc` with `QT_QPA_PLATFORM=offscreen`.

Run `python -m unittest -v tests.regtest_lcc` to exercise a watch-only wallet
with three address formats on a local Electrum server. This test tracks a
synthetic transaction from the mempool to confirmation. It uses a temporary
profile and synthetic regtest blocks, without a Core daemon or Merkle proofs.

Some upstream fixtures still assume other networks, Lightning or plugins
unavailable in LCC. To run the entire original compatibility suite as well,
use `python -m pytest tests` or select `include_upstream` when manually running
the tests workflow. Failures in that additional run are reported normally.

## Creating Binaries

- [Linux (tarball)](contrib/build-linux/sdist/README.md)
- [Linux (AppImage)](contrib/build-linux/appimage/README.md)
- [macOS](contrib/osx/README.md)
- [Windows](contrib/build-wine/README.md)
- [Android](contrib/android/Readme.md)


## Contributing

Any help testing the software, reporting or fixing bugs, reviewing pull requests
and recent changes, writing tests, or helping with outstanding issues is very welcome.
Implementing new features, or improving/refactoring the codebase, is of course
also welcome, but to avoid wasted effort, especially for larger changes,
we encourage discussing these on the [Electrum-LCC issue tracker](https://github.com/internauta1/litecoincash-electrum-wallet/issues) first.

Please improve translations on [Crowdin](https://crowdin.com/project/electrum).
