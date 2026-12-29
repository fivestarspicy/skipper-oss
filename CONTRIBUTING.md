# Contributing

Pull requests are welcome. For anything big, open an issue first so you don't build something we can't take.

Before you send one, run the tests: `cd pi && python3 -m pytest -q tests`. The README's [Tests](README.md#tests) section has the setup. If you changed something people use, update its page in [docs](docs/README.md) too. `python3 tools/check_docs.py` finds most of what you'd miss. If you tried it on a real Pi, say which one.

## Who owns your code

You do. When you send a pull request, you agree to this:

1. You wrote the code, or you have the right to share it. If part of it comes from somewhere else, say where, and what its license is.
2. It can be shared as part of Skipper under Skipper's [license](LICENSE), the AGPL version 3.
3. You also give fivestarspicy, who owns Skipper, and anyone who takes over the project, permission to use, change, share, sell and sublicense your code under any other license, open or closed. This covers your copyright and any patents of yours that your code uses. It's permanent, worldwide and free of charge.
4. You keep the copyright, and you can use your own code anywhere else, however you like.

The third point is there so Skipper can change its license or be sold one day without tracking down everyone who ever fixed a typo. Copies already shared under the AGPL stay under the AGPL.

The pull request form has a checkbox for this. We can't merge without it.
