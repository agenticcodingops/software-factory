import type { URL } from 'node:url';
interface Member { enabled: boolean, page: URL }
export function active(member: Member | null) {
  if (member === null) {
    return false;
  }
  if (!member.enabled) {
    return false;
  }
  return true;
}
