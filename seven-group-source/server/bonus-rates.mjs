const version = '2026-11-13';
const matrix = [
 {grade: 'Ассистент / Джуниор', infra: 20, buying: 50},
 {grade: 'Мидл (Middle)', infra: 50, buying: 200},
 {grade: 'Синьор (Senior)', infra: 100, buying: 250},
 {grade: 'Тимлид (Team Lead)', infra: 200, buying: 500},
 {grade: 'Хед (Head of Department)', infra: 300, buying: 1000},
 {grade: 'C-level', infra: 500, buying: null},
];

export function withCurrentBonusRates(data) {
 if (data.settings.bonusRatesVersion === version) return data;
 return {...data, settings: {...data.settings, bonusRatesVersion: version, matrix: structuredClone(matrix)}};
}
