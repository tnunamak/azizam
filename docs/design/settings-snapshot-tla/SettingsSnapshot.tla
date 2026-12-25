-------------------------- MODULE SettingsSnapshot --------------------------
\* Which settings a request uses after the owner was told that a change is saved. See README.md.
EXTENDS Naturals

CONSTANTS Conns, Reloads, \* kept-open connections; reloads that may run at the same time
          MaxSaves,
          Locked,         \* one reload reads the store and publishes before the next one reads it (_RELOAD_LOCK)
          DropInherited,  \* a request forgets the settings of the request whose context it was started in
          EarlySend,      \* a client may ask again before the server has closed the last response
          ReaderKeeps     \* the event loop keeps the context in which reading was resumed (asyncio; not uvloop)

VARIABLES saved, served, told,  \* versions: newest in the store, published, newest the owner was told is in use
          step, got,            \* each reload: what it does next, and the version it read
          sent, need,           \* each connection: a request waits to start; the version it must see at least
          run, bound,           \* the request that runs, and its version
          ctx                   \* the version in the context in which the next request starts (0: none)
vars == <<saved, served, told, step, got, sent, need, run, bound, ctx>>
settings == <<saved, served, told, step, got>>

Max(a, b) == IF a > b THEN a ELSE b

Init == /\ saved = 1 /\ served = 1 /\ told = 1
        /\ step = [w \in Reloads |-> "read"] /\ got = [w \in Reloads |-> 0]
        /\ sent = [c \in Conns |-> FALSE] /\ need = [c \in Conns |-> 0]
        /\ run = [c \in Conns |-> "none"] /\ bound = [c \in Conns |-> 0] /\ ctx = [c \in Conns |-> 0]

\* The commit in admin.db.
Save == /\ saved < MaxSaves /\ saved' = saved + 1
        /\ UNCHANGED <<served, told, step, got, sent, need, run, bound, ctx>>

\* reload_runtime_config: read the store, publish (one reference assignment), then answer the owner.
Read(w) == /\ step[w] = "read" /\ (Locked => \A x \in Reloads : step[x] # "publish")
           /\ got' = [got EXCEPT ![w] = saved] /\ step' = [step EXCEPT ![w] = "publish"]
           /\ UNCHANGED <<saved, served, told, sent, need, run, bound, ctx>>
Publish(w) == /\ step[w] = "publish" /\ served' = got[w] /\ step' = [step EXCEPT ![w] = "tell"]
              /\ UNCHANGED <<saved, told, got, sent, need, run, bound, ctx>>
Tell(w) == /\ step[w] = "tell" /\ told' = Max(told, got[w]) /\ step' = [step EXCEPT ![w] = "read"]
           /\ UNCHANGED <<saved, served, got, sent, need, run, bound, ctx>>

\* A client sends a request on a connection that is free, or whose last answer it has read to the end.
Send(c) == /\ ~sent[c] /\ run[c] \in (IF EarlySend THEN {"none", "answered"} ELSE {"none"})
           /\ sent' = [sent EXCEPT ![c] = TRUE] /\ need' = [need EXCEPT ![c] = told]
           /\ UNCHANGED <<settings, run, bound, ctx>>
\* SnapshotMiddleware: the request binds its settings once.
Start(c) == /\ sent[c] /\ run[c] = "none"
            /\ sent' = [sent EXCEPT ![c] = FALSE] /\ run' = [run EXCEPT ![c] = "works"]
            /\ bound' = [bound EXCEPT ![c] = IF ~DropInherited /\ ctx[c] # 0 THEN ctx[c] ELSE served]
            /\ ctx' = [ctx EXCEPT ![c] = IF ReaderKeeps THEN @ ELSE 0]
            /\ UNCHANGED <<settings, need>>
\* The web server stopped reading a large upload; the request itself starts the reading again.
ResumeUpload(c) == /\ ReaderKeeps /\ run[c] = "works" /\ ctx' = [ctx EXCEPT ![c] = bound[c]]
                   /\ UNCHANGED <<settings, sent, need, run, bound>>
\* The client has the whole answer; the server has not yet closed the response.
Answer(c) == /\ run[c] = "works" /\ run' = [run EXCEPT ![c] = "answered"]
             /\ UNCHANGED <<settings, sent, need, bound, ctx>>
\* The server closes the response. A request that came in before that is started from here, in this request's context.
Finish(c) == /\ run[c] = "answered" /\ run' = [run EXCEPT ![c] = "none"]
             /\ ctx' = [ctx EXCEPT ![c] = IF sent[c] THEN bound[c] ELSE @]
             /\ UNCHANGED <<settings, sent, need, bound>>

Next == \/ Save
        \/ \E w \in Reloads : Read(w) \/ Publish(w) \/ Tell(w)
        \/ \E c \in Conns : Send(c) \/ Start(c) \/ ResumeUpload(c) \/ Answer(c) \/ Finish(c)
Spec == Init /\ [][Next]_vars

TypeOK == /\ {saved, served, told} \subseteq 1..MaxSaves
          /\ step \in [Reloads -> {"read", "publish", "tell"}] /\ got \in [Reloads -> 0..MaxSaves]
          /\ sent \in [Conns -> BOOLEAN] /\ need \in [Conns -> 0..MaxSaves]
          /\ run \in [Conns -> {"none", "works", "answered"}]
          /\ bound \in [Conns -> 0..MaxSaves] /\ ctx \in [Conns -> 0..MaxSaves]
\* A request that was sent after the owner was told of a change sees that change.
SeesWhatWasTold == \A c \in Conns : run[c] = "works" => bound[c] >= need[c]
=============================================================================
