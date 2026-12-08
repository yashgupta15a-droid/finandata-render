import React, { useMemo, useState } from 'react';
import { View, Text, StyleSheet } from 'react-native';
import Svg, { Path, Line, Circle, Text as SvgText } from 'react-native-svg';

type Point = { underlying: number; pnl: number };
export default function PayoffChart({ points = [], breakevens = [], spot }: { points: Point[]; breakevens?: number[]; spot?: number }) {
  const [selected, setSelected] = useState<Point | null>(null);
  const width = 330, height = 220, pad = 30;
  const model = useMemo(() => {
    if (!points.length) return null;
    const xs = points.map(p => Number(p.underlying)); const ys = points.map(p => Number(p.pnl));
    const minX = Math.min(...xs), maxX = Math.max(...xs);
    const minY = Math.min(0, ...ys), maxY = Math.max(0, ...ys);
    const sx = (x: number) => pad + (x - minX) / ((maxX - minX) || 1) * (width - pad * 2);
    const sy = (y: number) => height - pad - (y - minY) / ((maxY - minY) || 1) * (height - pad * 2);
    return { sx, sy, minX, maxX, minY, maxY, path: points.map((p, i) => `${i ? 'L' : 'M'}${sx(p.underlying).toFixed(1)},${sy(p.pnl).toFixed(1)}`).join(' ') };
  }, [points]);
  if (!model) return <Text style={styles.muted}>Generate a payoff preview to see the chart.</Text>;
  const zeroY = model.sy(0);
  return <View style={styles.wrap}>
    <View style={styles.readout}><Text style={styles.readoutLabel}>Selected scenario</Text><Text style={styles.readoutValue}>{selected ? `${selected.underlying.toLocaleString('en-IN')} · ₹${selected.pnl.toLocaleString('en-IN', {maximumFractionDigits:0})}` : 'Tap chart to inspect'}</Text></View>
    <Svg width="100%" height={height} viewBox={`0 0 ${width} ${height}`}>
      <Line x1={pad} y1={zeroY} x2={width-pad} y2={zeroY} stroke="#9AA9BC" strokeDasharray="5 4" strokeWidth="1.5" />
      {breakevens.map((be, i) => <React.Fragment key={`${be}-${i}`}><Line x1={model.sx(be)} y1={pad/2} x2={model.sx(be)} y2={height-pad} stroke="#58B8FF" strokeDasharray="4 3" strokeWidth="1.5"/><SvgText x={Math.min(width-pad-8, Math.max(pad+8, model.sx(be)))} y={14 + i*13} fill="#58B8FF" fontSize="9" textAnchor="middle">BE {be.toLocaleString('en-IN')}</SvgText></React.Fragment>)}
      {spot != null && spot >= model.minX && spot <= model.maxX && <Line x1={model.sx(spot)} y1={pad/2} x2={model.sx(spot)} y2={height-pad} stroke="#F5C451" strokeDasharray="2 4" />}
      <Path d={model.path} fill="none" stroke="#F5C451" strokeWidth="3" strokeLinejoin="round" strokeLinecap="round" />
      {points.map((p, i) => <Circle key={i} cx={model.sx(p.underlying)} cy={model.sy(p.pnl)} r="7" fill="transparent" onPress={() => setSelected(p)} />)}
      {selected && <Circle cx={model.sx(selected.underlying)} cy={model.sy(selected.pnl)} r="5" fill="#FFFFFF" stroke="#F5C451" strokeWidth="2"/>}
      <SvgText x={pad} y={height-5} fill="#9AA9BC" fontSize="9">{model.minX.toLocaleString('en-IN')}</SvgText>
      <SvgText x={width-pad} y={height-5} fill="#9AA9BC" fontSize="9" textAnchor="end">{model.maxX.toLocaleString('en-IN')}</SvgText>
      <SvgText x={pad} y={height-pad-5} fill="#9AA9BC" fontSize="9">Underlying / expiry</SvgText>
    </Svg>
    <View style={styles.points}>
      {points.map((p, i) => <Text key={i} onPress={() => setSelected(p)} style={styles.pointHit} />)}
      <Text style={styles.muted}>Blue = breakeven · Gold = payoff · Dashed gold = current spot</Text>
    </View>
    {breakevens.length > 0 && <Text style={styles.beText}>Breakeven: {breakevens.map(x => x.toLocaleString('en-IN')).join(' · ')}</Text>}
  </View>;
}
const styles = StyleSheet.create({wrap:{backgroundColor:'#0E1B2D',borderRadius:16,padding:12},readout:{marginBottom:4},readoutLabel:{color:'#92A3B8',fontSize:11},readoutValue:{color:'#FFFFFF',fontWeight:'700',marginTop:3},muted:{color:'#91A1B5',fontSize:11,marginTop:8},points:{marginTop:2},pointHit:{display:'none'},beText:{color:'#58B8FF',fontWeight:'700',fontSize:12,marginTop:8}});
