--------------------------- MODULE LibraryCopies ---------------------------
(* One Library file and its copies on external storage. See README.md.     *)
(* A step here is one indivisible step in the code: one database           *)
(* transaction, one rename or unlink under the Library lock, or one        *)
(* request that reaches the storage server (which can be late).            *)
EXTENDS Naturals, FiniteSets

CONSTANTS MaxKey, MaxVersion, MaxMakes,
          NewKeyPerUpload,    \* FALSE: the object key is the file name, reused
          EvictChecksBytes,   \* FALSE: "a stored copy exists" is enough to free the local file
          ForgetWaits,        \* FALSE: a retired key is forgotten at the first "not there"
          FetchRechecks       \* FALSE: a finished fetch is published without looking again

VARIABLES live,     \* the item is in somebody's Library
          current,  \* version of its bytes (the metadata cleaner can replace them)
          local,    \* version in the folder, 0 = not here
          rows,     \* library_copies: [key, version, state]
          remote,   \* key -> version held by the server, 0 = nothing
          puts, dels, \* requests on their way; they may arrive late
          fetching, \* version being brought back, 0 = none
          nextKey, makes

vars == <<live, current, local, rows, remote, puts, dels, fetching, nextKey, makes>>

Keys == 1..MaxKey
Versions == 0..MaxVersion
States == {"sending", "stored", "retiring"}

TypeOK ==
  /\ live \in BOOLEAN /\ current \in 1..MaxVersion /\ local \in Versions
  /\ rows \subseteq [key: Keys, version: Versions, state: States]
  /\ remote \in [Keys -> Versions]
  /\ puts \subseteq (Keys \X Versions) /\ dels \subseteq Keys
  /\ fetching \in Versions /\ nextKey \in 1..(MaxKey + 1) /\ makes \in 0..MaxMakes

Init ==
  /\ live = TRUE /\ current = 1 /\ local = 1 /\ rows = {}
  /\ remote = [k \in Keys |-> 0] /\ puts = {} /\ dels = {}
  /\ fetching = 0 /\ nextKey = 1 /\ makes = 1

Retire(set) == {[r EXCEPT !.state = "retiring"] : r \in set}

(* prompt_metadata_migration._strip_file replaces the bytes in place *)
Clean ==
  /\ live /\ local # 0 /\ local = current /\ current < MaxVersion
  /\ current' = current + 1 /\ local' = current + 1
  /\ UNCHANGED <<live, rows, remote, puts, dels, fetching, nextKey, makes>>

(* the key is written to the database before anything is sent *)
PlanUpload ==
  /\ live /\ local # 0
  /\ ~\E r \in rows : r.state \in {"sending", "stored"} /\ r.version = local
  /\ IF NewKeyPerUpload
       THEN /\ nextKey <= MaxKey
            /\ rows' = rows \cup {[key |-> nextKey, version |-> local, state |-> "sending"]}
            /\ nextKey' = nextKey + 1
       ELSE /\ rows' = {[key |-> 1, version |-> local, state |-> "sending"]}
            /\ UNCHANGED nextKey
  /\ UNCHANGED <<live, current, local, remote, puts, dels, fetching, makes>>

(* the server refuses bytes that do not have the promised SHA-256; a stored copy is sent again when it is not whole *)
Send ==
  /\ \E r \in rows : /\ r.state \in {"sending", "stored"} /\ r.version = local
                     /\ puts' = puts \cup {<<r.key, r.version>>}
  /\ UNCHANGED <<live, current, local, rows, remote, dels, fetching, nextKey, makes>>

PutArrives ==
  /\ \E p \in puts : /\ remote' = [remote EXCEPT ![p[1]] = p[2]]
                     /\ puts' = puts \ {p}
  /\ UNCHANGED <<live, current, local, rows, dels, fetching, nextKey, makes>>

(* the stat after the upload; older copies of this file are retired in the same transaction *)
Prove ==
  /\ \E r \in rows :
       /\ r.state = "sending" /\ remote[r.key] = r.version
       /\ rows' = {[r EXCEPT !.state = "stored"]}
                    \cup Retire({q \in rows : q.key # r.key /\ q.version < r.version})
                    \cup {q \in rows : q.key # r.key /\ q.version >= r.version}
  /\ UNCHANGED <<live, current, local, remote, puts, dels, fetching, nextKey, makes>>

(* a "sending" row whose bytes are gone from the folder can never finish *)
GiveUpUpload ==
  /\ \E r \in rows : /\ r.state = "sending" /\ local # 0 /\ r.version # local
                     /\ rows' = (rows \ {r}) \cup Retire({r})
  /\ UNCHANGED <<live, current, local, remote, puts, dels, fetching, nextKey, makes>>

(* read the whole copy back, compare, unlink: all under the Library lock *)
FreeLocal ==
  /\ live /\ local # 0
  /\ \E r \in rows : /\ r.state = "stored" /\ remote[r.key] = r.version
                     /\ (EvictChecksBytes => r.version = local)
  /\ local' = 0
  /\ UNCHANGED <<live, current, rows, remote, puts, dels, fetching, nextKey, makes>>

FetchStart ==
  /\ live /\ local = 0 /\ fetching = 0
  /\ \E r \in rows : r.state = "stored" /\ remote[r.key] = r.version /\ fetching' = r.version
  /\ UNCHANGED <<live, current, local, rows, remote, puts, dels, nextKey, makes>>

FetchEnd ==
  /\ fetching # 0 /\ fetching' = 0
  /\ local' = IF ~FetchRechecks \/ (live /\ local = 0 /\ fetching = current) THEN fetching ELSE local
  /\ UNCHANGED <<live, current, rows, remote, puts, dels, nextKey, makes>>

(* the last owner deletes: rows are retired first, then the file goes, under the lock *)
Delete ==
  /\ live /\ live' = FALSE /\ rows' = Retire(rows) /\ local' = 0
  /\ UNCHANGED <<current, remote, puts, dels, fetching, nextKey, makes>>

(* the same content is made again and gets the same public name *)
MakeAgain ==
  /\ ~live /\ makes < MaxMakes
  /\ live' = TRUE /\ current' = 1 /\ local' = 1 /\ makes' = makes + 1
  /\ UNCHANGED <<rows, remote, puts, dels, fetching, nextKey>>

SendDelete ==
  /\ \E r \in rows : r.state = "retiring" /\ dels' = dels \cup {r.key}
  /\ UNCHANGED <<live, current, local, rows, remote, puts, fetching, nextKey, makes>>

DeleteArrives ==
  /\ \E k \in dels : remote' = [remote EXCEPT ![k] = 0] /\ dels' = dels \ {k}
  /\ UNCHANGED <<live, current, local, rows, puts, fetching, nextKey, makes>>

(* a retired key leaves the table when the server says "not there" and no upload to it can still arrive *)
Forget ==
  /\ \E r \in rows : /\ r.state = "retiring" /\ remote[r.key] = 0
                     /\ (ForgetWaits => ~\E p \in puts : p[1] = r.key)
                     /\ rows' = rows \ {r}
  /\ UNCHANGED <<live, current, local, remote, puts, dels, fetching, nextKey, makes>>

(* the process dies: only the fetch in progress is lost *)
Crash == fetching # 0 /\ fetching' = 0
         /\ UNCHANGED <<live, current, local, rows, remote, puts, dels, nextKey, makes>>

Next == \/ Clean \/ PlanUpload \/ Send \/ PutArrives \/ Prove \/ GiveUpUpload \/ FreeLocal
        \/ FetchStart \/ FetchEnd \/ Delete \/ MakeAgain \/ SendDelete \/ DeleteArrives
        \/ Forget \/ Crash

Spec == Init /\ [][Next]_vars

(* Every item in a Library has one whole copy of its current bytes that Azizam knows of. *)
NeverLost ==
  live => \/ local = current
          \/ \E r \in rows : /\ r.state = "stored" /\ r.version = current
                             /\ remote[r.key] = current

(* A deleted file never comes back to this computer. *)
DeletedStaysDeleted == ~live => local = 0

(* Nothing lies on the server that Azizam does not know of (so nothing deleted is left there). *)
NothingForgotten == \A k \in Keys : remote[k] # 0 => \E r \in rows : r.key = k
=============================================================================
