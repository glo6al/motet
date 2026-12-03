export type WatchOwnerDesktopBinding = {
  version: 1;
  native_id: string;
  project: string;
  port: number;
  grant_id: string;
};
declare module 'claude-code' {
  interface PluginState {
    'watch-owner': { desktopBinding: WatchOwnerDesktopBinding | null };
  }
}
