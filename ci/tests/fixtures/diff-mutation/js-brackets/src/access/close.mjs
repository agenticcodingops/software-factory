export function close(user, log = []) {
  if (user.admin) { // only admins
    log.push('audit');
    log.push('closing');
  }
    log.push('remove');
    log.push('clear');
    log.push('close');
  return log;
}

export function limit(count) {
  return count + 2;
}
