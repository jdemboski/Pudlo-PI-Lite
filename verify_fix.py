import re
_NON_ACTION_PREFIXES = frozenset({'question','q','answer','answered by','answered','decision','risk','note','discussion','topic','agenda','attendee','presenter','facilitator'})

# Should be BLOCKED (Q&A format — pipe-delimited)
line1 = 'Question | Answer Provided | Answered By'
seg1 = re.split(r'[|]', line1)[0].strip().lower()
print('Q&A blocked:', seg1 in _NON_ACTION_PREFIXES)  # True

# Should PASS (valid action item — colon is owner delimiter, not pipe)
line2 = 'Risk: Escalate vendor contract issue'
seg2 = re.split(r'[|]', line2)[0].strip().lower()
print('Risk owner passes:', seg2 not in _NON_ACTION_PREFIXES)  # True

# Should PASS (regular owner:desc format)
line3 = 'Geoffrey D Kohler: Continue working with Dromont team'
seg3 = re.split(r'[|]', line3)[0].strip().lower()
print('Good action passes:', seg3 not in _NON_ACTION_PREFIXES)  # True
