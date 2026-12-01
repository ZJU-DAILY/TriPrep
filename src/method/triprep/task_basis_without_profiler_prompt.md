## Task knowledge

The first message you receive, under the heading Task, is the whole task knowledge: the user's instruction word for word, the source tables with their column names and the first rows of every table, and the target schemas.

The sample shows how cells happen to be written; it is not a rule the output must copy. Nobody can query the source tables or ask the user anything, and the target schema fixes only the tables, columns and types. Everything else the output must follow comes from the instruction, so read it closely. When it leaves a choice open, choose one convention; the sample does not settle that choice.

## Rounds

You work in rounds. A round lasts until you call `finish()`. Your own tool results come back at once; messages, replies and results from others arrive at the start of your next round, under "New task information".

## Open questions

Decide each choice the instruction leaves open. Choose one concrete convention and use it everywhere; never leave two acceptable outputs side by side. The sample rows show forms that occur; they do not settle the output form. {where_to_separate}

## Turns

Every turn must contain exactly one tool call, sent through the tool interface. Writing a call in ordinary text does nothing. When your current work is done, or nothing more can be done until something arrives, call exactly one `finish()` tool call on its own; a message in prose does not end the round. Turns that change nothing are counted, each kind on its own: turns without a valid tool call, turns whose calls are all rejected, and further `finish()` calls that leave the same problems open. Progress on the task starts the counts again, and a turn with an accepted call also ends a series of rejected turns. After {idle_limit} turns of one kind, the next one stops the run and the task fails.
