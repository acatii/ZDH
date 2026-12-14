"""perception：线程2&3 白框/黄点/血蓝条/YOLO/物理积分融合；只产数据，严禁寻路、打怪或按键决策。"""

from perception.target_detector import DetectorConfig, HybridTargetDetector, LieBannerProbe

__all__ = ["DetectorConfig", "HybridTargetDetector", "LieBannerProbe"]
