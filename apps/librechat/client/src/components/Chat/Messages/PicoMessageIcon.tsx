import { memo, type ComponentProps } from 'react';
import WeiyujiMark from '~/components/Endpoints/WeiyujiMark';
import MessageIcon, { arePropsEqual } from './MessageIcon';

export default memo(function PicoMessageIcon(props: ComponentProps<typeof MessageIcon>) {
  if (props.iconData?.isCreatedByUser === true) {
    return <MessageIcon {...props} />;
  }

  return (
    <div
      title="微与积"
      style={{ width: 28.8, height: 28.8 }}
      className="relative flex items-center justify-center overflow-hidden rounded-full bg-[#E8F4F8] p-0.5"
    >
      <WeiyujiMark size={28.8} />
    </div>
  );
}, arePropsEqual);
