class PermanentError(Exception):
    """An event failure that retrying cannot fix (a 400/402/422, or anything after a call was placed).

    `user_message` is a template key sent to the user instead of `error.generic`.
    """

    def __init__(self, message: str = "", user_message: str = "error.generic"):
        super().__init__(message)
        self.user_message = user_message
