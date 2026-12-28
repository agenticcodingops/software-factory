export function price(order, rate) {
  return order.vip
    ? order.base
    : rate;
}

export function fee(order) {
  if (order.vip)
    return order.base;
  return order.fee;
}

export class Account {
  number =
    String;
  label;
  secret = 'a';
}

export function owner(order) {
  return order
    ?.owner
    .name;
}

export function level(value, order) {
  let seen = 0;
  switch (value) {
    case 0:
      seen += 1;
    case order.name:
      seen += 1;
  }
  return seen;
}

export function numbers(orders) {
  const found = [];
  for (const {
    number,
    name,
  } of orders) found.push(number);
  return found;
}

function need(order) {
  if (!order) throw new Error('no order');
  return order;
}

export function open(order) {
  return need(order)
    .key;
}

export function pick(order, keys) {
  return need(order)
    [keys.name];
}

export function parts(order) {
  const {
    number,
    level: other,
  } = need(order);
  return [number, other];
}

export function entry(order, keys) {
  return {
    number: need(order).number,
    [
      keys.name
    ]: () => 1n,
  };
}

const shared = {};
class Same {
  constructor() {
    return shared;
  }
}

export function method(globalThis, keys) {
  return {
    [
      keys.name
    ]() {},
  };
}

export class Shared extends Same {
  name;
}

export class Hidden {
  #pin = 1;
  #name = 2;
  read(order) {
    return need(order)
      .#name;
  }
}

export function label(order) {
  return `${need(order).number}
    of the name`;
}

export function kind(order, bases) {
  const first = need(order),
    Kind = class extends bases.name {};
  return [first, Kind];
}
