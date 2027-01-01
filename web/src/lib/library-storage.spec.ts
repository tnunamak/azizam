import { describe, expect, it } from "vitest";

import { ApiError } from "./api";
import {
  connectBody,
  copyProgressPercent,
  EMPTY_FORM,
  fileCount,
  filesAndSize,
  formFromStorage,
  formReady,
  formatStorageBytes,
  hasWorkLeft,
  onlyThereSentence,
  pollIntervalMs,
  refusalSentence,
  sinceSentence,
  storageHeadline,
  tooLargeSentence,
  type ConnectedLibraryStorage,
  type LibraryStorageView,
} from "./library-storage";

const storage = (
  overrides: Partial<ConnectedLibraryStorage> = {},
): ConnectedLibraryStorage => ({
  address: "https://s3.example.com",
  bucket: "azizam",
  folder: "library",
  region: "us-east-1",
  state: "ok",
  since: null,
  message: null,
  copied: { files: 5581, bytes: 44_000_000_000 },
  to_copy: { files: 0, bytes: 0 },
  only_there: { files: 0, bytes: 0 },
  keep_here_gb: 10,
  no_room: false,
  too_large: 0,
  unreadable: 0,
  ...overrides,
});

const view = (connected: ConnectedLibraryStorage | null): LibraryStorageView => ({
  revision: "7",
  here: { path: "/srv/library", files: 5581, bytes: 44_000_000_000 },
  storage: connected,
});

describe("library storage words", () => {
  it("says sizes, work left, trouble and times in plain words", () => {
    // reads sizes the way a bucket shows them
    expect(formatStorageBytes(0)).toBe("0 B");
    expect(formatStorageBytes(512)).toBe("512 B");
    expect(formatStorageBytes(44_000_000_000)).toBe("44 GB");
    expect(formatStorageBytes(3_000_000_000)).toBe("3 GB");
    expect(formatStorageBytes(1_500_000)).toBe("1.5 MB");
    expect(formatStorageBytes(412_000_000)).toBe("412 MB");
    expect(formatStorageBytes(2_400_000_000_000)).toBe("2.4 TB");

    // counts files with their size
    expect(fileCount(1)).toBe("1 file");
    expect(fileCount(5581)).toBe("5,581 files");
    expect(filesAndSize({ files: 5581, bytes: 44_000_000_000 })).toBe(
      "5,581 files, 44 GB",
    );

    // says all copied, work left, or the server's own sentence
    expect(storageHeadline(storage())).toBe(
      "All files are there: 5,581 files, 44 GB",
    );
    expect(
      storageHeadline(
        storage({ to_copy: { files: 412, bytes: 3_000_000_000 } }),
      ),
    ).toBe("3 GB still to copy (412 files)");
    expect(
      storageHeadline(
        storage({
          state: "unreachable",
          message: "Your storage does not answer.",
        }),
      ),
    ).toBe("Your storage does not answer.");
    expect(storageHeadline(storage({ state: "refused" }))).toBe(
      "Your storage is not answering.",
    );

    // knows when work is left and how far along it is
    expect(hasWorkLeft(storage())).toBe(false);
    expect(hasWorkLeft(null)).toBe(false);
    const copying = storage({
      copied: { files: 10, bytes: 3_000_000_000 },
      to_copy: { files: 5, bytes: 1_000_000_000 },
    });
    expect(hasWorkLeft(copying)).toBe(true);
    expect(copyProgressPercent(copying)).toBe(75);
    expect(copyProgressPercent(storage())).toBe(100);

    // asks again in 5 seconds while copying, else in a minute
    expect(pollIntervalMs(view(null))).toBe(60_000);
    expect(pollIntervalMs(view(storage()))).toBe(60_000);
    expect(
      pollIntervalMs(
        view(storage({ to_copy: { files: 1, bytes: 1 } })),
      ),
    ).toBe(5_000);
    expect(pollIntervalMs(undefined)).toBe(60_000);

    // names when it stopped answering, with the date when it is not today
    const now = new Date(2026, 11, 31, 15, 0).getTime();
    const today = new Date(2026, 11, 31, 14, 10).getTime() / 1000;
    const yesterday = new Date(2026, 11, 30, 14, 10).getTime() / 1000;
    const lastYear = new Date(2025, 11, 30, 14, 10).getTime() / 1000;
    expect(sinceSentence(today, now)).toBe("Since 2:10 PM");
    expect(sinceSentence(yesterday, now)).toBe("Since Dec 30, 2:10 PM");
    expect(sinceSentence(lastYear, now)).toBe("Since Dec 30, 2025, 2:10 PM");
    expect(sinceSentence(null, now)).toBeNull();

    // says which files stay only here, and why disconnect waits
    expect(tooLargeSentence(0)).toBeNull();
    expect(tooLargeSentence(1)).toBe(
      "1 file is too large to copy and stays only on this computer.",
    );
    expect(tooLargeSentence(2)).toBe(
      "2 files are too large to copy and stay only on this computer.",
    );
    expect(onlyThereSentence(storage())).toBeNull();
    const away = { files: 12, bytes: 300 };
    expect(onlyThereSentence(storage({ only_there: away }))).toMatch(
      /^12 files are only on this storage, so make sure it has a backup\./,
    );
    expect(
      onlyThereSentence(
        storage({ only_there: away, keep_here_gb: null, no_room: true }),
      ),
    ).toBe("12 files cannot come back: the disk of this computer is too full.");
  });

  it("fills and sends the form, and shows a refusal as it is", () => {
    // opens Change keys with everything but the keys
    expect(formFromStorage(storage())).toEqual({
      address: "https://s3.example.com",
      bucket: "azizam",
      folder: "library",
      region: "us-east-1",
      accessKey: "",
      secretKey: "",
    });

    // waits for address, bucket and both keys, folder and region optional
    expect(formReady(EMPTY_FORM)).toBe(false);
    const filled = {
      ...EMPTY_FORM,
      address: "https://s3.example.com",
      bucket: "azizam",
      accessKey: "key",
      secretKey: "secret",
    };
    expect(formReady(filled)).toBe(true);
    expect(formReady({ ...filled, secretKey: "  " })).toBe(false);
    expect(connectBody({ ...filled, address: " https://s3.example.com " })).toEqual({
      address: "https://s3.example.com",
      bucket: "azizam",
      folder: "",
      region: "",
      access_key_id: "key",
      secret_access_key: "secret",
    });

    // shows the gateway's refusal sentence as it is
    expect(
      refusalSentence(
        new ApiError(
          "library_storage_refused",
          "The storage refused those keys.",
          502,
        ),
      ),
    ).toBe("The storage refused those keys.");
    expect(
      refusalSentence(new ApiError("settings_conflict", "Changed.", 409)),
    ).toBe("This changed elsewhere; reload to see the latest.");
    expect(refusalSentence(new Error("No answer."))).toBe("No answer.");
    expect(refusalSentence(null)).toBe("That didn’t work. Try again.");
  });
});
