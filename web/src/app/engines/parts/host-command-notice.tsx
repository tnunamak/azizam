import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { hostCommandsApi, hostCommandsKey } from "@/lib/engines-api";

export function useHostCommandsOff(enabled: boolean): boolean {
  const { data } = useQuery({
    queryKey: hostCommandsKey,
    queryFn: hostCommandsApi.get,
    enabled,
    retry: false,
    refetchOnWindowFocus: "always",
  });
  return enabled && data?.enabled === false;
}

export function processDriver(record: object): string | undefined {
  const { process, lifecycle } = record as {
    process?: { driver?: string; legacy_lifecycle?: { driver?: string } };
    lifecycle?: { driver?: string };
  };
  if (process?.driver === "process" && [undefined, "", "external", "none"].includes(process.legacy_lifecycle?.driver)) {
    return "process";
  }
  return process?.legacy_lifecycle?.driver ?? process?.driver ?? lifecycle?.driver;
}

export function startsOnDemand(record: object): boolean {
  const driver = processDriver(record);
  return driver === "process" || driver === "command";
}

export function HostCommandsLink({ newTab = false }: { newTab?: boolean }) {
  return (
    <Link href="/settings#computer-commands" target={newTab ? "_blank" : undefined} className="text-link underline-offset-4 hover:underline">
      Allow it in Settings, under Computer commands
    </Link>
  );
}

export function HostCommandsNotice() {
  return <>It is on, but Azizam may not start programs yet. <HostCommandsLink />.</>;
}
