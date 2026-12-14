import json

import bm

from ddtrace import config
from ddtrace.propagation import _utils as utils
from ddtrace.propagation import http


class HTTPPropagationExtract(bm.Scenario):
    headers: str
    extra_headers: int
    wsgi_style: bool
    styles: str
    # None (config does not set it) or "generic": HTTPPropagator.extract; "environ": WSGI environ extractor;
    # "lowercase": extractor for mappings with lower case keys
    carrier: str

    def generate_headers(self):
        headers = json.loads(self.headers)
        if self.wsgi_style:
            headers = {utils.get_wsgi_header(header): value for header, value in headers.items()}

        for i in range(self.extra_headers):
            header = f"x-test-header-{i}"
            if self.wsgi_style:
                header = utils.get_wsgi_header(header)
            headers[header] = str(i)

        return headers

    def run(self):
        if self.styles:
            config._propagation_style_extract = self.styles.split(",") if ("," in self.styles) else [self.styles]
            if "none" in config._propagation_style_extract:
                config._propagation_style_extract.remove("none")

        headers = self.generate_headers()

        # DEV: configs that do not set a carrier reach us as None, or as the string "None" via the pyperf workers
        carrier = "generic" if self.carrier in (None, "None", "") else self.carrier
        # DEV: older versions of ddtrace do not have the integration specific extractors
        extract = {
            "generic": http.HTTPPropagator.extract,
            "environ": getattr(http.HTTPPropagator, "_extract_environ", http.HTTPPropagator.extract),
            "lowercase": getattr(http.HTTPPropagator, "_extract_lowercase", http.HTTPPropagator.extract),
        }[carrier]

        def _(loops):
            for _ in range(loops):
                extract(headers)

        yield _
