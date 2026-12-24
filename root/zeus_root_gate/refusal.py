"""One refusal of the gate: which rule, the HTTP status, and the one short sentence the key page shows."""

# rule -> (status, sentence). The sentence never quotes the request, and says "Nothing ran" only where that is sure: a
# try that Zeus forgot (a full disk, a kill) may have reached root. The rules are in the order they are checked.
RULES = {
    "peer": (403, "This address answers only the key page."),
    "slots": (503, "Zeus is busy; try again in a moment."),
    "head": (400, "The request could not be read."),
    "method": (405, "Only POST is allowed."),
    "path": (404, "There is nothing at this address."),
    "chunked": (411, "A request needs its length; a chunked body is refused."),
    "length": (411, "A request needs exactly one length."),
    "size": (413, "The request is too big."),
    "origin": (403, "This address answers only the key page."),
    "content-type": (415, "Only JSON is accepted."),
    "crowd": (429, "Too many requests at once from this device; try again in a moment."),
    "body": (400, "The request was not in the expected shape."),
    "identity": (403, "Zeus could not tell which device and login this is."),
    "owner": (403, "This login may not use the key page."),
    "rate": (429, "Too many tries; wait a few minutes."),
    "files": (503, "Root's settings could not be read. Look at the last runs before you try again."),
    "action": (404, "This action is not on the list. Nothing ran."),
    "key": (404, "This key is not registered for this device. Nothing ran."),
    "game": (409, "A game is running; try after the game. Nothing ran."),
    "nonce": (409, "Zeus does not know this try of this device. Look at the last runs before you start again."),
    "expired": (409, "This try took too long. Look at the last runs before you start again."),
    "credential": (409, "This key was not offered for this try. Nothing ran."),
    "waiting": (503, "Root has not taken the earlier tries yet; wait a moment."),
    "run": (404, "This device started no such run."),
    "window": (409, "No registration is open. Start at the PC."),
    "tries": (429, "Too many registration tries; start again at the PC."),
    "failed": (500, "Something went wrong in the gate. Try again."),
}


class Refused(Exception):
    def __init__(self, rule):
        super().__init__(rule)
        self.rule = rule
        self.status, self.sentence = RULES[rule]
