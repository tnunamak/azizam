------------------------------ MODULE CardRules ------------------------------
(* One graphics card, the engines that share it, and the rule in gateway/card_rules.py.

   An engine is HELD from the first request that starts work on it until its work ends. A request joins a holding that
   was GRANTED (its room was checked). A holding carried over a restart only keeps others out.
   A holding has the largest amount any of its requests stated, until it ends. A request that needs more than that does
   not join: it needs room like any other. A reading remembers the largest amount each engine worked with since it began: a
   large job that ended meanwhile may have left memory that the reading does not show.
   Any other request needs room: what its engine must still take, beside what every engine that worked since the
   reading began may still take, must fit in the free memory of that reading.
   A reading has two parts that are not one step: the memory of each engine, then the free memory. *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS Cap,            \* memory of the card
          Reqs,           \* which of the requests in On take part
          ResidentFirst,  \* TRUE: a reading takes the engines' memory first, then the free memory
          CountEnded,     \* TRUE: an engine that worked since the reading began counts, also when its work ended
          BootHolds,      \* TRUE: after a restart an engine with its own queue is held until its queue reads empty
          CarriedJoins,   \* TRUE (wrong): a request joins a holding carried over a restart, unchecked
          HeldNotAsked,   \* TRUE: an engine that is held is never asked to unload
          JoinsUnchecked, \* TRUE (wrong): a request joins a holding that was granted for a smaller amount
          UnloadSeen,     \* TRUE: when an engine was unloaded, the readings no longer say it has memory
          Deadline        \* TRUE: a wait may end at its deadline

Engines == {"graph", "decide", "speech"}
Queued  == {"graph"}                       \* answers before its work ends
Need    == [graph |-> 3, decide |-> 2, speech |-> 1]
On      == [g1 |-> "graph", g2 |-> "graph", d1 |-> "decide", d2 |-> "decide", s1 |-> "speech"]
Want    == [g1 |-> 3, g2 |-> 1, d1 |-> 2, d2 |-> 2, s1 |-> 1]   \* what the request's kind of work takes: g2 is a small job

VARIABLES res,        \* memory each engine has
          held, granted,
          amt,        \* the amount of a holding
          load,       \* what the work inside an engine really takes
          queue,      \* work inside an engine that answers before its work ends
          seq, seen,  \* requests sent to an engine, and that count when its queue last read empty (99: never)
          unloading, st, line,
          half, rd,   \* the reading in progress and the last whole one
          selfs, oom, boots
vars == <<res, held, granted, amt, load, queue, seq, seen, unloading, st, line, half, rd, selfs, oom, boots>>
card == <<res, unloading, half, selfs, oom, boots>>

Zero == [e \in Engines |-> 0]
None == [on |-> FALSE, res |-> Zero, free |-> 0, since |-> Zero]

RECURSIVE Sum(_, _)
Sum(f, S) == IF S = {} THEN 0 ELSE LET x == CHOOSE x \in S : TRUE IN f[x] + Sum(f, S \ {x})
Free       == Cap - Sum(res, Engines)
Minus(a, b) == IF a > b THEN a - b ELSE 0
Max(a, b)   == IF a > b THEN a ELSE b
Count(e)   == Cardinality({r \in Reqs : On[r] = e /\ st[r] = "sent"})
Working(e) == Count(e) > 0 \/ queue[e] > 0

Amount(x)  == Max(IF held[x] THEN amt[x] ELSE 0, IF CountEnded THEN rd.since[x] ELSE 0)
Growth(x)  == Minus(Amount(x), rd.res[x])
Wanted(r)  == Max(Want[r], IF held[On[r]] THEN amt[On[r]] ELSE 0)
Own(r)     == Minus(Max(Wanted(r), Amount(On[r])), rd.res[On[r]])
Joins(r)   == granted[On[r]] /\ (JoinsUnchecked \/ Want[r] <= amt[On[r]])
Others(e)  == Engines \ {e}   \* an engine that did no work since the reading began has the amount 0
Fits(r)    == /\ rd.on /\ ~unloading[On[r]]
              /\ Own(r) + Sum([x \in Engines |-> Growth(x)], Others(On[r])) <= rd.free

Init == /\ res = [graph |-> 0, decide |-> 2, speech |-> 1]
        /\ held = [e \in Engines |-> FALSE] /\ granted = held /\ amt = Zero /\ load = Zero /\ queue = Zero /\ seq = Zero
        /\ seen = [e \in Engines |-> 99] /\ unloading = held
        /\ st = [r \in Reqs |-> "new"] /\ line = <<>>
        /\ half = None /\ rd = None /\ selfs = 0 /\ oom = FALSE /\ boots = 0

Send(r) == LET e == On[r] IN
  /\ st' = [st EXCEPT ![r] = "sent"]
  /\ held' = [held EXCEPT ![e] = TRUE] /\ granted' = [granted EXCEPT ![e] = TRUE]
  /\ amt' = [amt EXCEPT ![e] = Wanted(r)] /\ load' = [load EXCEPT ![e] = Max(@, Want[r])]
  /\ seq' = [seq EXCEPT ![e] = @ + 1]
  /\ queue' = IF e \in Queued THEN [queue EXCEPT ![e] = @ + 1] ELSE queue
  /\ rd' = [rd EXCEPT !.since[e] = Max(@, Wanted(r))] /\ half' = [half EXCEPT !.since[e] = Max(@, Wanted(r))]

\* A request that needs no more memory passes a line; one that needs more joins its end.
Arrive(r) == LET e == On[r] IN
  /\ st[r] = "new"
  /\ IF Joins(r) \/ (Fits(r) /\ (line = <<>> \/ Own(r) = 0))
       THEN Send(r) /\ UNCHANGED line
       ELSE /\ st' = [st EXCEPT ![r] = "waiting"] /\ line' = Append(line, r)
            /\ UNCHANGED <<held, granted, amt, load, seq, queue, rd, half>>
  /\ UNCHANGED <<res, seen, unloading, selfs, oom, boots>>

ReadBegin == /\ ~half.on
             /\ half' = [on |-> TRUE, res |-> IF ResidentFirst THEN res ELSE Zero,
                         free |-> IF ResidentFirst THEN 0 ELSE Free, 
                         since |-> [e \in Engines |-> IF held[e] THEN amt[e] ELSE 0]]
             /\ UNCHANGED <<res, held, granted, amt, load, queue, seq, seen, unloading, st, line, rd, selfs, oom, boots>>
ReadEnd == /\ half.on
           /\ rd' = [half EXCEPT !.res = IF ResidentFirst THEN @ ELSE res,
                                 !.free = IF ResidentFirst THEN Free ELSE @]
           /\ half' = None
           /\ UNCHANGED <<res, held, granted, amt, load, queue, seq, seen, unloading, st, line, selfs, oom, boots>>

Idle(e) == {x \in Engines \ {e} : (HeldNotAsked => ~held[x]) /\ ~unloading[x] /\ rd.res[x] > 0 /\ res[x] > 0}
Decide == LET r == Head(line) e == On[Head(line)] IN
  /\ line # <<>> /\ rd.on
  /\ IF Joins(r) \/ Fits(r)
       THEN Send(r) /\ line' = Tail(line) /\ UNCHANGED unloading
       ELSE /\ \E x \in Idle(e) : unloading' = [unloading EXCEPT ![x] = TRUE]
            /\ UNCHANGED <<st, held, granted, amt, load, seq, queue, line, rd, half>>
  /\ UNCHANGED <<res, seen, selfs, oom, boots>>

Unloaded(e) == /\ unloading[e] /\ unloading' = [unloading EXCEPT ![e] = FALSE] /\ res' = [res EXCEPT ![e] = 0]
               /\ rd' = [rd EXCEPT !.res[e] = IF UnloadSeen THEN 0 ELSE @]
               /\ half' = [half EXCEPT !.res[e] = IF UnloadSeen THEN 0 ELSE @]
               /\ UNCHANGED <<held, granted, amt, load, queue, seq, seen, st, line, selfs, oom, boots>>
\* An idle engine empties itself on its own timer, and the gateway is not told. (Not inside a reading: see README.)
SelfUnload(e) == /\ selfs = 0 /\ selfs' = 1 /\ ~half.on /\ ~Working(e) /\ ~unloading[e] /\ res[e] > 0
                 /\ res' = [res EXCEPT ![e] = 0]
                 /\ UNCHANGED <<held, granted, amt, load, queue, seq, seen, unloading, st, line, half, rd, oom, boots>>

Grow(e) == /\ Working(e) /\ res[e] < load[e]
           /\ IF Free > 0 THEN res' = [res EXCEPT ![e] = @ + 1] /\ UNCHANGED oom ELSE oom' = TRUE /\ UNCHANGED res
           /\ UNCHANGED <<held, granted, amt, load, queue, seq, seen, unloading, st, line, half, rd, selfs, boots>>
Finish(r) == LET e == On[r] IN
  /\ st[r] = "sent" /\ (e \in Queued \/ res[e] >= load[e])
  /\ st' = [st EXCEPT ![r] = "done"]
  /\ held' = [held EXCEPT ![e] = e \in Queued \/ Count(e) > 1]
  /\ granted' = [granted EXCEPT ![e] = @ /\ held'[e]]
  /\ amt' = [amt EXCEPT ![e] = IF held'[e] THEN @ ELSE 0] /\ load' = [load EXCEPT ![e] = IF held'[e] THEN @ ELSE 0]
  /\ UNCHANGED <<queue, seq, seen, line, rd, card>>
QueueStep(e) == /\ queue[e] > 0 /\ res[e] >= load[e] /\ queue' = [queue EXCEPT ![e] = @ - 1]
                /\ load' = [load EXCEPT ![e] = IF queue[e] = 1 THEN 0 ELSE @]
                /\ UNCHANGED <<held, granted, amt, seq, seen, st, line, rd, card>>
\* The queue is read empty; then the holding ends, unless a request came in between.
ReadQueue(e) == /\ e \in Queued /\ held[e] /\ Count(e) = 0 /\ queue[e] = 0 /\ seen[e] # seq[e]
                /\ seen' = [seen EXCEPT ![e] = seq[e]]
                /\ UNCHANGED <<held, granted, amt, load, queue, seq, st, line, rd, card>>
Settle(e) == /\ e \in Queued /\ held[e] /\ Count(e) = 0 /\ seen[e] = seq[e]
             /\ held' = [held EXCEPT ![e] = FALSE] /\ granted' = [granted EXCEPT ![e] = FALSE]
             /\ amt' = [amt EXCEPT ![e] = 0]
             /\ UNCHANGED <<load, queue, seq, seen, st, line, rd, card>>

\* The client goes away, or the wait reaches its deadline.
Leave(r, how) == /\ st[r] = "waiting" /\ st' = [st EXCEPT ![r] = how]
                 /\ line' = SelectSeq(line, LAMBDA x : x # r)
                 /\ UNCHANGED <<held, granted, amt, load, queue, seq, seen, rd, card>>

\* The gateway stops and starts: its holdings, waits and readings are gone; the engines go on.
Restart == /\ boots = 0 /\ boots' = 1
           /\ st' = [r \in Reqs |-> IF st[r] \in {"waiting", "sent"} THEN "gone" ELSE st[r]]
           /\ held' = [e \in Engines |-> BootHolds /\ e \in Queued]
           /\ granted' = [e \in Engines |-> CarriedJoins /\ held'[e]]
           /\ amt' = [e \in Engines |-> IF held'[e] THEN Need[e] ELSE 0]
           /\ load' = [e \in Engines |-> IF e \in Queued THEN load[e] ELSE 0]
           /\ line' = <<>> /\ half' = None /\ rd' = None
           /\ unloading' = [e \in Engines |-> FALSE] /\ seen' = [e \in Engines |-> 99]
           /\ UNCHANGED <<res, queue, seq, selfs, oom>>

Next == \/ \E r \in Reqs : Arrive(r) \/ Finish(r) \/ Leave(r, "gone") \/ (Deadline /\ Leave(r, "refused"))
        \/ ReadBegin \/ ReadEnd \/ Decide \/ Restart
        \/ \E e \in Engines : Unloaded(e) \/ SelfUnload(e) \/ Grow(e) \/ QueueStep(e) \/ ReadQueue(e) \/ Settle(e)

Fair == /\ WF_vars(ReadBegin) /\ WF_vars(ReadEnd) /\ SF_vars(Decide)
        /\ \A r \in Reqs : WF_vars(Finish(r))
        /\ \A e \in Engines : WF_vars(Unloaded(e)) /\ WF_vars(Grow(e)) /\ WF_vars(QueueStep(e))
                              /\ WF_vars(ReadQueue(e)) /\ WF_vars(Settle(e))
Spec == Init /\ [][Next]_vars /\ Fair

NoShortage == ~oom
NoGhost == /\ \A i \in 1..Len(line) : st[line[i]] = "waiting"
           /\ \A r \in Reqs : st[r] = "waiting" => \E i \in 1..Len(line) : line[i] = r
WorkIsHeld == \A e \in Engines : Working(e) => held[e]
NeverUnloadedAtWork == \A e \in Engines : unloading[e] => ~Working(e)
WaitEnds == \A r \in Reqs : (st[r] = "waiting") ~> (st[r] # "waiting")
=============================================================================
