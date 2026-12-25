# An app chooses the format of a song

Status: design. In the release with expiring media only if it stays this small; otherwise the one after.

An app that asks for music or sound gets a lossless file, about 20 MB for three minutes. An app that only plays the song can now ask for a
smaller one: `"response_format": "mp3"` in the request, the field that speech has already. A song is then about 4 to 6 MB.

- **Values:** `native` (default, as today: what the workflow gives), `flac`, `wav`, `mp3`, `opus`, `aac`. Not `pcm`: a stored file needs a header.
  Anything else is the plain error of today, with the list.
- **Nothing changes without the field.** An app that keeps masters says nothing and gets the same bytes as today.
- **Nothing stored is converted.** The rule is only for new requests.
- **A smaller format is never turned into a lossless one.** If the workflow gives a lossy file and the request says `flac` or `wav`, the request is
  refused: a bigger file with the same loss helps nobody. Splitting a song and editing it keep working from what is stored.
- **One file.** The song is converted before it is stored. The Library, the job, the link and the asset have the chosen format, and no lossless
  copy stays behind. If the conversion fails, the job fails with a message; it never hands out another format without saying so.
- **Where:** the check in `gateway/engine_protocol/audio_graph.py` (`_check_response_format`) and the step that stores the result of an audio job. The
  converter is the one that speech uses. Quality is fixed per format as data (mp3 256 kbit/s, opus 160, aac 256); no request field for it until someone asks.

## Check before building

1. The speech converter takes 48 kHz stereo and minutes of sound without holding the whole song in memory several times.
2. The two routes that make sound (`/v1/audio/generations` and the workflow call) store their result in one place. If they do not, this is not small.
3. Every place that reads a stored song by its ending (`splitting`, `editing`, the Library's player, the radio's import) accepts the five formats.

## Proof

One request per format: the ending, the content type, the length within 0.1 s of the native song, and stereo stays stereo. A request without the
field gives byte for byte what it gave before.
