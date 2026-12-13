// Notification channels of a team, or of the platform when no team is given (design §13.3).
import { admin } from "./admin";
import { api } from "./endpoints";
import type { NotifyChannel, NotifyChannelInput, NotifyChannelUpdate, NotifyTest, Page } from "./types";

export interface ChannelApi {
  list: () => Promise<Page<NotifyChannel>>;
  create: (body: NotifyChannelInput) => Promise<NotifyChannel>;
  update: (id: string, body: NotifyChannelUpdate) => Promise<NotifyChannel>;
  remove: (id: string) => Promise<void>;
  test: (id: string) => Promise<NotifyTest>;
}

export function channelApi(team: string | null): ChannelApi {
  if (team === null) {
    return {
      list: admin.notifyChannels,
      create: admin.createNotifyChannel,
      update: admin.updateNotifyChannel,
      remove: admin.deleteNotifyChannel,
      test: admin.testNotifyChannel,
    };
  }
  return {
    list: () => api.notifyChannels(team),
    create: (body) => api.createNotifyChannel(team, body),
    update: (id, body) => api.updateNotifyChannel(team, id, body),
    remove: (id) => api.deleteNotifyChannel(team, id),
    test: (id) => api.testNotifyChannel(team, id),
  };
}
