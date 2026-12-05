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
    # "generic" (HTTPPropagator.extract), "environ" (WSGI environ extractor) or "lowercase" (lower-case dict extractor)
    carrier: str = "generic"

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

        # DEV: older versions of ddtrace do not have the integration specific extractors
        extract = {
            "generic": http.HTTPPropagator.extract,
            "environ": getattr(http.HTTPPropagator, "_extract_environ", http.HTTPPropagator.extract),
            "lowercase": getattr(http.HTTPPropagator, "_extract_lowercase", http.HTTPPropagator.extract),
        }[self.carrier]

        def _(loops):
            for _ in range(loops):
                extract(headers)

        yield _
