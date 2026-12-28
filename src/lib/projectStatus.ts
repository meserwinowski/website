export const projectStatuses = [
  'completed',
  'ongoing',
  'planning',
  'draft',
  'archived',
] as const;

export type ProjectStatus = (typeof projectStatuses)[number];

export function isPublicProject(status: ProjectStatus): boolean {
  return status === 'completed' || status === 'ongoing';
}

export function isArchivedProject(status: ProjectStatus): boolean {
  return status === 'archived';
}

export function isDraft(data: { status?: string; draft?: boolean }): boolean {
  return data.status === 'draft' || data.draft === true;
}

export function showProject(data: { status: ProjectStatus; draft?: boolean }, preview: boolean) {
  if (data.status === 'planning' || isArchivedProject(data.status)) return false;
  return isDraft(data) ? preview : isPublicProject(data.status);
}
