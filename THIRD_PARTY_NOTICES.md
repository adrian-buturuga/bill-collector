# Third-party notices

## utilitati_romania

`tools/discovery/ppc.py`, `tools/discovery/engie.py`,
`src/bill_collector/connectors/engie.py`, `src/bill_collector/connectors/ppc.py` and
`src/bill_collector/connectors/soap.py` contain
request formats, field names and small pieces of logic adapted from
[HAForgeLabs/utilitati_romania](https://github.com/HAForgeLabs/utilitati_romania), used under
the following licence.

```text
MIT License

Copyright (c) 2026 Marius Onițiu

Portions of this software are derived from open-source Home Assistant custom
integrations originally authored by Cristian Necrea and published under the MIT License.

Copyright (c) 2024 Cristian Necrea
Copyright (c) 2026 Cristian Necrea

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

```

## ha-digi-ro

`tools/discovery/digi.py`, `src/bill_collector/connectors/digi.py` and
`src/bill_collector/connectors/digi_pages.py` contain request formats, field names, what is
looked for on the pages and small pieces of logic adapted from
[mbaciu/ha-digi-ro](https://github.com/mbaciu/ha-digi-ro) at `75af4a4`, used under the MIT
licence below. Its NOTICE says that it adapts the login, two-factor authentication and invoice
parsing logic of utilitati_romania by HAForgeLabs, and passes on that project's copyright
notices, which are repeated here.

```text
MIT License

Copyright (c) 2026 PanTeraS

Digi Romania - Home Assistant integration
Copyright (c) 2026 PanTeraS

Upstream, utilitati_romania by HAForgeLabs (https://github.com/HAForgeLabs/utilitati_romania):

Copyright (c) 2026 Marius Onițiu
Copyright (c) 2024 Cristian Necrea
Copyright (c) 2026 Cristian Necrea

Portions of that work are themselves derived from Home Assistant custom
integrations originally authored by Cristian Necrea and published under
the MIT License.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

```

## MyVodafone România

`tools/discovery/vodafone.py` and `src/bill_collector/connectors/vodafone.py` contain request
formats, field names, the shape of the pasted tokens and small pieces of logic adapted from
[RazvanR1/Vodafone](https://github.com/RazvanR1/Vodafone) at `de577ff`, used under the
following licence.

```text
MIT License

Copyright (c) 2026 RazvanR1

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

```

## htmx 2.0.11

`src/bill_collector/web/static/htmx.min.js` is `dist/htmx.min.js` of the npm package
`htmx.org` 2.0.11, unchanged, with SHA-256
`d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717`. A test compares the two.
Where it came from is also recorded in `htmx.json` beside it. It is used under the following
licence.

```text
Zero-Clause BSD
=============

Permission to use, copy, modify, and/or distribute this software for
any purpose with or without fee is hereby granted.

THE SOFTWARE IS PROVIDED “AS IS” AND THE AUTHOR DISCLAIMS ALL
WARRANTIES WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES
OF MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE
FOR ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY
DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN
AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT
OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
```
