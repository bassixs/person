type Can = (permission: string) => boolean;

export const canReadPersonas = (can: Can) => can("persona.read_all") || can("persona.read_active");
export const canReadTopics = (can: Can) => can("topic.read_all") || can("topic.read_active");
