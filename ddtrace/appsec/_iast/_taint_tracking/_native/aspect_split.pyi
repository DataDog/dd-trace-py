# These aspects can forward the result of a user-defined method.
def _aspect_split(
    orig_function: object = None, flag_added_args: int = 0, *args: object, **kwargs: object
) -> object: ...
def _aspect_rsplit(
    orig_function: object = None, flag_added_args: int = 0, *args: object, **kwargs: object
) -> object: ...
def _aspect_splitlines(
    orig_function: object = None, flag_added_args: int = 0, *args: object, **kwargs: object
) -> object: ...
